"""
pick_engine.py — 實戰選股（四階段）

放在 backend/calculators/。網站（/picks API）與 tools/pick_stocks.py 共用。

規則（業主 11/9 確認，11/10 修改第四階段）
  第一階段 初步排除
    - 完整性：最近 3 個完整會計年度 + 最近連續 8 季財報；必要欄位缺漏 → 排除
      （產業不適用的指標標 N/A，不算缺漏）
    - 長期虧損：最近 3 年「歸屬母公司稅後淨利」至少 2 年 < 0 → 排除
    - 流動性：近 20 個交易日平均成交金額 < 3,000 萬 → 排除
  第二階段 基本面評分
    - 各指標換算成百分位（0–100，越好越高）
    - 比較對象：同產業；同產業（通過第一階段）不到 MIN_GROUP 檔時，改跟全部成分股比
      （只跟 1、2 檔比會讓單獨一檔的產業每項都拿滿分）
    - 獲利 30%：ROE 8、ROA 5、EPS 5、毛利率 4、營業利益率 4、稅後淨利率 4
      成長 30%：營收成長率 15、EPS 成長率 15
      穩健 20%：負債比率 10（越低越好）、流動比率 10
      估值 20%：本益比 8（越低越好）、股價淨值比 7（越低越好）、殖利率 5
    - N/A 的指標不計，權重按比例分給同構面其他指標
  第三階段 風險
    - 近 60 個交易日年化波動率：75–90 百分位提醒、90–100 百分位排除
    - 重大訊息：人工檢查（附 MOPS 連結）
  兩種版本（method），可以同時保留、各自追蹤報酬率：
    v1 原版（11/10 回報）：同產業百分位（產業只有 1、2 檔也只跟自己比），第四階段取總分前三名
    v2 新版（11/17 回報）：小產業改跟全部成分股比，第四階段改為三種代表股各一檔（如下）
  第四階段（v2）三檔代表股（不重複）
    1. 高獲利代表：獲利能力分數最高；同分比 ROE → ROA → 營業利益率
    2. 高成長代表：剩餘股票中成長能力分數最高；同分比營收成長率 → EPS 成長率 → 稅後淨利成長率
    3. 穩健價值代表：剩餘股票中，估值分數 ≥ 50（同組中位數以上）者，財務穩健分數最高；
       同分比負債比率（低）→ 流動比率 → 股價淨值比（低）
"""

import json
import math
import os
import time
from datetime import date, datetime, timedelta

import pandas as pd

from data_source import _fetch_with_retry, FINMIND_TOKEN
from scraper import cache
import financials as F
from stock_data import get_constituents, get_price_series
from calculators.stock_selection import equal_weight_portfolio, to_normalized_points

N_YEARS     = 3
N_QUARTERS  = 8
MIN_MONEY   = 30_000_000
MONEY_DAYS  = 20
VOL_DAYS    = 60
VOL_EXCLUDE = 90
VOL_WARN    = 75
MIN_GROUP   = 5
VALUE_OK    = 50
DEFAULT_ETF = "0050@2026-10-16"
BENCHMARK   = "0050"

PICKS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "picks")

# (key, 名稱, 構面, 權重, 越大越好, 單位)
INDICATORS = [
    ("roe",              "ROE",       "獲利能力", 8,  True,  "%"),
    ("roa",              "ROA",       "獲利能力", 5,  True,  "%"),
    ("eps",              "EPS",       "獲利能力", 5,  True,  "元"),
    ("gross_margin",     "毛利率",     "獲利能力", 4,  True,  "%"),
    ("operating_margin", "營業利益率",  "獲利能力", 4,  True,  "%"),
    ("net_margin",       "稅後淨利率",  "獲利能力", 4,  True,  "%"),
    ("revenue_growth",   "營收成長率",  "成長能力", 15, True,  "%"),
    ("eps_growth",       "EPS 成長率", "成長能力", 15, True,  "%"),
    ("debt_ratio",       "負債比率",    "財務穩健", 10, False, "%"),
    ("current_ratio",    "流動比率",    "財務穩健", 10, True,  "%"),
    ("per",              "本益比",     "價值評估", 8,  False, "倍"),
    ("pbr",              "股價淨值比",  "價值評估", 7,  False, "倍"),
    ("dividend_yield",   "殖利率",     "價值評估", 5,  True,  "%"),
]
IND = {k: dict(label=l, dim=d, weight=w, higher=h, unit=u) for k, l, d, w, h, u in INDICATORS}
DIMENSIONS   = {"獲利能力": 30, "成長能力": 30, "財務穩健": 20, "價值評估": 20}
FINANCIAL_NA = {"gross_margin", "operating_margin", "debt_ratio", "current_ratio"}
PARTIAL_OK   = {"eps_growth"}

METHODS = {
    "v1": "原版：總分前三名",
    "v2": "新版：獲利、成長、穩健價值代表股各一檔",
}
DEFAULT_METHOD = "v2"

PICK_SLOTS = [
    dict(slot=1, title="高獲利代表股", dim="獲利能力", tie=[("roe", True), ("roa", True), ("operating_margin", True)]),
    dict(slot=2, title="高成長代表股", dim="成長能力", tie=[("revenue_growth", True), ("eps_growth", True), ("ni_growth", True)]),
    dict(slot=3, title="穩健價值代表股", dim="財務穩健", tie=[("debt_ratio", False), ("current_ratio", True), ("pbr", False)]),
]


# ── 資料 ──────────────────────────────────────────
def _fetch(dataset, stock_id=None, start=None, end=None):
    params = {"dataset": dataset, "token": FINMIND_TOKEN}
    if stock_id:
        params["data_id"] = stock_id
    if start:
        params["start_date"] = start
    if end:
        params["end_date"] = end
    body = _fetch_with_retry(params)
    time.sleep(0.3)
    return body.get("data", []) if isinstance(body, dict) else []


def _cached(key, fn, hours=12):
    hit = cache.get(key, max_age_hours=hours)
    if hit is not None:
        return hit
    val = fn()
    if val:
        cache.set(key, val)
    return val


def _industry_map():
    rows = _cached("pick_info_v1", lambda: _fetch("TaiwanStockInfo"), hours=24 * 7)
    out = {}
    for r in rows or []:
        out.setdefault(str(r.get("stock_id")), r.get("industry_category") or "其他")
    return out


def last_complete_year(pick: date) -> int:
    return pick.year - 1 if pick >= date(pick.year, 4, 1) else pick.year - 2


def expected_quarters(pick: date, n: int = N_QUARTERS):
    """選股日已過公告期限的最近 n 季（Q1 5/15、Q2 8/14、Q3 11/14、Q4 隔年 3/31）"""
    def deadline(y, q):
        return {1: date(y, 5, 15), 2: date(y, 8, 14), 3: date(y, 11, 14), 4: date(y + 1, 3, 31)}[q]
    y, q, out = pick.year, 4, []
    while len(out) < n:
        if deadline(y, q) < pick:
            out.append((y, q))
        q -= 1
        if q == 0:
            y, q = y - 1, 4
    return out


def _avg(xs, partial=False):
    vals = [x for x in xs if x is not None]
    if not vals or (not partial and len(vals) < len(xs)):
        return None
    return sum(vals) / len(vals)


def _growth(cur, prev):
    return (cur - prev) / prev * 100 if (cur is not None and prev and prev > 0) else None


def _stock_raw(sid, pick: date, end_year: int):
    start = f"{end_year - N_YEARS - 1}-01-01"
    end   = (pick - timedelta(days=1)).isoformat()
    fs = _cached(f"pick_fs_{sid}_{start}_{end}", lambda: _fetch("TaiwanStockFinancialStatements", sid, start, end)) or []
    bs = _cached(f"pick_bs_{sid}_{start}_{end}", lambda: _fetch("TaiwanStockBalanceSheet", sid, start, end)) or []
    years = list(range(end_year - N_YEARS + 1, end_year + 1))
    fin = F.compute_annual(fs, bs, years) if fs else None

    ni = []
    if fs:
        idx = F._index(fs)
        ni_s = F._first(idx, F.NET_INCOME_KEYS)
        cum = F._is_cumulative(idx.get("Revenue", {}))
        ni = [F._annual(ni_s, y, cum) for y in [years[0] - 1] + years]

    quarters = set()
    for r in fs:
        d = datetime.strptime(r["date"][:10], "%Y-%m-%d")
        quarters.add((d.year, (d.month - 1) // 3 + 1))

    p_start = (pick - timedelta(days=150)).isoformat()
    prices = _cached(f"pick_px_{sid}_{p_start}_{end}", lambda: _fetch("TaiwanStockPrice", sid, p_start, end)) or []
    valuation = F.get_valuation(sid, pick.isoformat()) or {}
    return fin, ni, quarters, prices, valuation


def _price_stats(prices):
    if not prices:
        return None, None, None, None
    df = pd.DataFrame(prices)
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").drop_duplicates("date")
    df = df[df["close"] > 0]
    if df.empty:
        return None, None, None, None
    money = float(df["Trading_money"].tail(MONEY_DAYS).mean()) if "Trading_money" in df else None
    rets = df["close"].pct_change().dropna().tail(VOL_DAYS)
    vol = float(rets.std() * math.sqrt(252) * 100) if len(rets) >= 20 else None
    last = df.iloc[-1]
    return money, vol, round(float(last["close"]), 2), last["date"].strftime("%Y-%m-%d")


def _close_on(sid, d: date):
    if d > date.today():
        return None
    rows = _fetch("TaiwanStockPrice", sid, d.isoformat(), d.isoformat())
    return round(float(rows[0]["close"]), 2) if rows else None


# ── 純計算（不連網，方便測試）──────────────────────
def percentile(values: pd.Series, higher: bool) -> pd.Series:
    """中位排名百分位：(名次 − 0.5) / 檔數 × 100，越好越高。只有一檔時給 50（無從比較）"""
    v = values.astype(float)
    n = v.notna().sum()
    if n == 0:
        return v * float("nan")
    r = v.rank(ascending=higher, method="average")
    return (r - 0.5) / n * 100


def percentile_v1(values: pd.Series, higher: bool) -> pd.Series:
    """原版百分位：名次 / 檔數 × 100（第一名一定是 100，只有一檔時也是 100）"""
    return values.astype(float).rank(pct=True, ascending=higher) * 100


def score(df: pd.DataFrame, method: str = DEFAULT_METHOD) -> pd.DataFrame:
    """df：通過第一階段的股票，含各指標數值、industry。回傳加上 p_*、比較組、構面分數、總分
    v1：一律同產業比、percentile_v1；v2：同產業不到 MIN_GROUP 檔改跟全部成分股比、percentile"""
    df = df.copy()
    counts = df["industry"].value_counts()
    min_group = MIN_GROUP if method == "v2" else 1
    pct_fn = percentile if method == "v2" else percentile_v1
    df["peer_group"] = df["industry"].map(lambda x: x if counts.get(x, 0) >= min_group else "全部成分股")
    df["peer_size"]  = df["peer_group"].map(lambda g: int(counts.get(g, 0)) if g != "全部成分股" else len(df))

    for key, ind in IND.items():
        p = pd.Series(float("nan"), index=df.index)
        for g in df["peer_group"].unique():
            members = df.index[df["peer_group"] == g]
            base = df[key] if g == "全部成分股" else df.loc[members, key]   # 小產業跟全部成分股比
            p.loc[members] = pct_fn(base, ind["higher"]).loc[members]
        df[f"p_{key}"] = p

    for dim in DIMENSIONS:
        keys = [k for k, i in IND.items() if i["dim"] == dim]
        def dim_score(row, keys=keys):
            tot = ws = 0.0
            for k in keys:
                v = row[f"p_{k}"]
                if pd.notna(v):
                    tot += v * IND[k]["weight"]
                    ws += IND[k]["weight"]
            return tot / ws if ws else float("nan")
        df[dim] = df.apply(dim_score, axis=1)

    def total(row):
        tot = ws = 0.0
        for dim, w in DIMENSIONS.items():
            if pd.notna(row[dim]):
                tot += row[dim] * w
                ws += w
        return tot / ws if ws else float("nan")
    df["總分"] = df.apply(total, axis=1)
    df["穩健價值分數"] = df[["財務穩健", "價值評估"]].mean(axis=1, skipna=True)
    return df


def choose_picks(cand: pd.DataFrame):
    """第四階段：三檔代表股，不重複。回傳 [(slot dict, row, note)]"""
    used, out = set(), []
    for slot in PICK_SLOTS:
        pool = cand[~cand["stock_id"].isin(used) & cand[slot["dim"]].notna()]
        note = ""
        if slot["slot"] == 3:
            ok = pool[pool["價值評估"] >= VALUE_OK]
            if ok.empty:
                note = f"沒有估值分數 ≥ {VALUE_OK} 的候選股，改為只看財務穩健分數"
            else:
                pool = ok
        if pool.empty:
            continue
        keys = [slot["dim"]] + [k for k, _ in slot["tie"]]
        asc  = [False] + [not hi for _, hi in slot["tie"]]
        row = pool.sort_values(keys, ascending=asc, na_position="last").iloc[0]
        used.add(row["stock_id"])
        out.append((slot, row, note))
    return out


def choose_picks_v1(cand: pd.DataFrame):
    """原版第四階段：總分前三名（cand 已依總分排序）"""
    return [(dict(slot=i + 1, title=f"總分第 {i + 1} 名", dim=None), row, "")
            for i, (_, row) in enumerate(cand.head(3).iterrows())]


def _fmt_val(key, v):
    if v is None or pd.isna(v):
        return "—"
    u = IND[key]["unit"] if key in IND else "%"
    return f"{v:.2f}{'%' if u == '%' else ' ' + u}"


def _reason_v1(row):
    parts = [f"總分 {row['總分']:.1f}（第 {int(row['rank'])} 名）",
             "構面分數：" + "、".join(f"{d} {row[d]:.1f}" for d in DIMENSIONS if pd.notna(row[d]))]
    top = sorted(((row[f"p_{k}"], k) for k in IND if pd.notna(row.get(f"p_{k}")) and pd.notna(row.get(k))),
                 reverse=True)[:3]
    if top:
        parts.append("領先指標：" + "、".join(f"{IND[k]['label']} {_fmt_val(k, row[k])}（第 {p:.0f} 百分位）" for p, k in top))
    parts.append(f"比較對象：{row['peer_group']}（{int(row['peer_size'])} 檔）")
    return "；".join(parts)


def _reason(slot, row, note):
    if slot["dim"] is None:
        return _reason_v1(row)
    dim = slot["dim"]
    parts = [f"{dim}分數 {row[dim]:.1f}，為候選股中最高"]
    if slot["slot"] == 3:
        parts = [f"財務穩健分數 {row['財務穩健']:.1f}（候選股中估值合理者最高），價值評估分數 {row['價值評估']:.1f}"]
    keys = [k for k, i in IND.items() if i["dim"] == dim] if slot["slot"] != 3 else \
           [k for k, i in IND.items() if i["dim"] in ("財務穩健", "價值評估")]
    shown = []
    for k in keys:
        if pd.notna(row.get(k)) and pd.notna(row.get(f"p_{k}")):
            shown.append(f"{IND[k]['label']} {_fmt_val(k, row[k])}（第 {row[f'p_{k}']:.0f} 百分位）")
    if shown:
        parts.append("、".join(shown))
    parts.append(f"比較對象：{row['peer_group']}（{int(row['peer_size'])} 檔）")
    parts.append(f"總分 {row['總分']:.1f}")
    if note:
        parts.append(note)
    return "；".join(parts)


# ── 主流程 ────────────────────────────────────────
def _clean(v):
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    if hasattr(v, "item"):
        v = v.item()
        return None if isinstance(v, float) and math.isnan(v) else v
    return v


def run_pick(pick: date, etf_id: str = DEFAULT_ETF, progress=None, method: str = DEFAULT_METHOD) -> dict:
    if method not in METHODS:
        raise ValueError(f"不支援的版本：{method}（可用 {', '.join(METHODS)}）")
    etf = get_constituents(etf_id)
    if not etf:
        raise ValueError(f"找不到成分股名單 {etf_id}")
    end_year = last_complete_year(pick)
    need_q   = expected_quarters(pick)
    inds     = _industry_map()
    cons     = etf["constituents"]

    rows = []
    for i, c in enumerate(cons, 1):
        sid, name = c["stock_id"], c["name"]
        if progress:
            progress(i, len(cons), sid, name)
        fin, ni, quarters, prices, val = _stock_raw(sid, pick, end_year)
        money, vol, close, close_date = _price_stats(prices)
        is_fin = bool(fin and fin.get("is_financial"))
        r = {"stock_id": sid, "name": name, "industry": inds.get(sid, "其他"), "is_financial": is_fin,
             "avg_money_20d": money, "volatility_60d": vol, "ref_close": close, "ref_close_date": close_date,
             "exclude": [], "warn": [], "na": []}
        missing = []
        for key, ind in IND.items():
            if is_fin and key in FINANCIAL_NA:
                r[key] = None
                r["na"].append(ind["label"])
                continue
            if key in ("per", "pbr", "dividend_yield"):
                v = val.get(key)
                if v is None and not (key == "per" and val):      # 虧損時沒有本益比，不算缺漏
                    missing.append(ind["label"])
            else:
                v = _avg((fin or {}).get(key) or [None] * N_YEARS, partial=key in PARTIAL_OK)
                if v is None:
                    missing.append(ind["label"])
            r[key] = v
        ni3 = ni[1:] if ni else []
        r["ni_growth"] = _avg([_growth(ni[j], ni[j - 1]) for j in range(1, len(ni))], partial=True) if ni else None

        miss_q = [q for q in need_q if q not in quarters]
        if not fin:
            r["exclude"].append("抓不到財報")
        else:
            if missing:
                r["exclude"].append("資料缺漏：" + "、".join(missing))
            if miss_q:
                r["exclude"].append("缺季報：" + "、".join(f"{y}Q{q}" for y, q in miss_q))
            if not ni3 or any(x is None for x in ni3):
                r["exclude"].append("稅後淨利資料不足 3 年")
            elif sum(1 for x in ni3 if x < 0) >= 2:
                r["exclude"].append("最近 3 年有 2 年以上虧損")
        if money is None:
            r["exclude"].append("無成交資料")
        elif money < MIN_MONEY:
            r["exclude"].append(f"20 日均成交金額 {money / 1e8:.2f} 億 < 0.3 億")
        r["stage"] = 1 if r["exclude"] else None
        rows.append(r)

    df = pd.DataFrame(rows)
    s1 = df[df["stage"].isna()].copy()
    if s1.empty:
        raise ValueError("沒有股票通過第一階段")
    s1 = score(s1, method)

    vol_fn = percentile if method == "v2" else percentile_v1
    s1["vol_pct"] = vol_fn(s1["volatility_60d"], higher=True)   # 波動越大，百分位越高
    for i, r in s1.iterrows():
        if pd.notna(r["vol_pct"]) and r["vol_pct"] > VOL_EXCLUDE:
            s1.at[i, "exclude"] = r["exclude"] + [f"波動率 {r['volatility_60d']:.1f}%（第 {r['vol_pct']:.0f} 百分位）"]
            s1.at[i, "stage"] = 3
        elif pd.notna(r["vol_pct"]) and r["vol_pct"] > VOL_WARN:
            s1.at[i, "warn"] = r["warn"] + [f"波動率偏高 {r['volatility_60d']:.1f}%（第 {r['vol_pct']:.0f} 百分位）"]

    cand = s1[s1["stage"].isna()].sort_values("總分", ascending=False).copy()
    cand["rank"] = range(1, len(cand) + 1)
    chosen = choose_picks(cand) if method == "v2" else choose_picks_v1(cand)

    picks = []
    for slot, row, note in chosen:
        picks.append({
            "slot": slot["slot"], "title": slot["title"],
            "stock_id": row["stock_id"], "name": row["name"], "industry": row["industry"],
            "peer_group": row["peer_group"], "peer_size": int(row["peer_size"]),
            "scores": {d: _clean(round(row[d], 1)) for d in DIMENSIONS},
            "total_score": _clean(round(row["總分"], 1)), "total_rank": int(row["rank"]),
            "stable_value_score": _clean(round(row["穩健價值分數"], 1)),
            "warn": row["warn"],
            "reason": _reason(slot, row, note),
            "ref_close": row["ref_close"], "ref_close_date": row["ref_close_date"],
            "pick_close": _close_on(row["stock_id"], pick),
            "mops_news": f"https://mops.twse.com.tw/mops/#/web/t05st01?companyId={row['stock_id']}",
        })

    # 全部股票（給網頁表格與 CSV）
    s1 = s1.merge(cand[["stock_id", "rank"]], on="stock_id", how="left")
    stocks = []
    keep = ["stock_id", "name", "industry", "is_financial", "avg_money_20d", "volatility_60d",
            "ref_close", "ref_close_date", "exclude", "warn", "na", "stage", "ni_growth"] + list(IND)
    extra = ["peer_group", "peer_size", "vol_pct", "rank", "總分", "穩健價值分數"] + list(DIMENSIONS) + [f"p_{k}" for k in IND]
    s1_map = {r["stock_id"]: r for r in s1.to_dict("records")}
    for r in df.to_dict("records"):
        src = s1_map.get(r["stock_id"], r)
        item = {k: _clean(src.get(k)) for k in keep}
        item.update({k: _clean(src.get(k)) for k in extra})
        item["rank"] = int(item["rank"]) if item["rank"] is not None else None
        item["peer_size"] = int(item["peer_size"]) if item["peer_size"] is not None else None
        item["exclude"] = list(src.get("exclude") or [])
        item["warn"] = list(src.get("warn") or [])
        item["picked"] = next((p["slot"] for p in picks if p["stock_id"] == r["stock_id"]), None)
        stocks.append(item)
    stocks.sort(key=lambda x: (x["rank"] is None, x["rank"] or 0, x["stock_id"]))

    return {
        "id": f"{pick.isoformat()}_{method}", "method": method, "method_label": METHODS[method],
        "pick_date": pick.isoformat(), "universe": etf_id, "benchmark": BENCHMARK,
        "fiscal_years": [end_year - N_YEARS + 1, end_year],
        "quarters": [f"{y}Q{q}" for y, q in reversed(need_q)],
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "rules": {"min_avg_money_20d": MIN_MONEY, "vol_warn_pct": VOL_WARN, "vol_exclude_pct": VOL_EXCLUDE,
                  "min_group": MIN_GROUP if method == "v2" else 1, "value_ok": VALUE_OK, "dimensions": DIMENSIONS,
                  "indicators": [{"key": k, **v} for k, v in IND.items()]},
        "counts": {"universe": len(df), "stage1_passed": len(s1), "stage3_passed": len(cand)},
        "picks": picks,
        "stocks": stocks,
    }


# ── 存檔 ──────────────────────────────────────────
def save(result: dict) -> str:
    os.makedirs(PICKS_DIR, exist_ok=True)
    tag = result.get("id") or result["pick_date"]
    path = os.path.join(PICKS_DIR, f"picks_{tag}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    cols = ["rank", "stock_id", "name", "industry", "peer_group", "總分"] + list(DIMENSIONS) + \
           ["穩健價值分數", "volatility_60d", "vol_pct", "avg_money_20d"] + list(IND) + [f"p_{k}" for k in IND]
    df = pd.DataFrame(result["stocks"])
    df["picked"] = df["picked"].map(lambda s: next((p["title"] for p in result["picks"] if p["slot"] == s), "") if s else "")
    for c in ("exclude", "warn", "na"):
        df[c] = df[c].map(lambda x: "；".join(x) if isinstance(x, list) else "")
    df[["picked"] + cols + ["exclude", "warn", "na"]].to_csv(
        os.path.join(PICKS_DIR, f"scores_{tag}.csv"), index=False, encoding="utf-8-sig")
    return path


def _read(path):
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    if "stocks" not in d:                      # 第 4 週命令列版的舊格式，網頁讀不了
        return None
    if "method" not in d:                      # 第 5 週存的檔案（沒有版本欄位）= 新版
        d.update(id=f"{d['pick_date']}_v2", method="v2", method_label=METHODS["v2"])
    return d


def list_saved():
    if not os.path.isdir(PICKS_DIR):
        return []
    seen = {}
    for fn in sorted(os.listdir(PICKS_DIR)):
        if fn.startswith("picks_") and fn.endswith(".json"):
            try:
                d = _read(os.path.join(PICKS_DIR, fn))
            except Exception:
                d = None
            if not d:
                continue
            # 同一個 id 有新舊兩種檔名時，以新檔名（picks_<日期>_<版本>.json）為準
            if d["id"] in seen and fn == f"picks_{d['pick_date']}.json":
                continue
            seen[d["id"]] = {"id": d["id"], "pick_date": d["pick_date"], "method": d["method"],
                             "method_label": d["method_label"], "universe": d.get("universe"),
                             "created_at": d.get("created_at"),
                             "picks": [f"{p['name']}（{p['stock_id']}）" for p in d.get("picks", [])]}
    return sorted(seen.values(), key=lambda x: (x["pick_date"], x["method"]), reverse=True)


def load(pick_id: str) -> dict:
    """pick_id：<日期>_<版本>，例如 2026-11-09_v1；只給日期時當作新版"""
    if "_" not in pick_id:
        pick_id = f"{pick_id}_v2"
    date_str = pick_id.split("_")[0]
    for fn in (f"picks_{pick_id}.json", f"picks_{date_str}.json"):
        path = os.path.join(PICKS_DIR, fn)
        if os.path.exists(path):
            d = _read(path)
            if d and d["id"] == pick_id:
                return d
    raise FileNotFoundError(pick_id)


def fill_close(pick_id: str) -> dict:
    d = load(pick_id)
    day = datetime.strptime(d["pick_date"], "%Y-%m-%d").date()
    for p in d["picks"]:
        p["pick_close"] = _close_on(p["stock_id"], day)
    save(d)
    return d


# ── 追蹤：選股日收盤 → 今天 ─────────────────────────
def track(result: dict, end: str = None) -> dict:
    start = result["pick_date"]
    end = end or date.today().isoformat()
    series, out = {}, []
    for p in result["picks"]:
        s, adjusted, source = get_price_series(p["stock_id"], start, end, with_source=True)
        item = {"slot": p["slot"], "title": p["title"], "stock_id": p["stock_id"], "name": p["name"],
                "pick_close": p.get("pick_close"), "adjusted": adjusted, "source": source}
        if len(s) >= 1:
            series[p["stock_id"]] = s
            item.update(start_date=s.index[0].strftime("%Y-%m-%d"), end_date=s.index[-1].strftime("%Y-%m-%d"),
                        days=len(s) - 1, period_return=round(float(s.iloc[-1] / s.iloc[0] - 1), 6),
                        series=to_normalized_points(s))
        out.append(item)

    port = equal_weight_portfolio(series) if series else pd.Series(dtype=float)
    bench, b_adj, b_src = get_price_series(result.get("benchmark", BENCHMARK), start, end, with_source=True)

    def ret(s):
        return round(float(s.iloc[-1] / s.iloc[0] - 1), 6) if len(s) >= 2 else None

    p_ret, b_ret = ret(port), ret(bench)
    return {
        "id": result.get("id"), "method": result.get("method"), "method_label": result.get("method_label"),
        "pick_date": start, "end": end,
        "last_date": port.index[-1].strftime("%Y-%m-%d") if len(port) else None,
        "days": max(len(port) - 1, 0),
        "picks": out,
        "portfolio": {"label": "三檔等權重", "period_return": p_ret, "series": to_normalized_points(port)},
        "benchmark": {"label": f"{result.get('benchmark', BENCHMARK)} 元大台灣50", "period_return": b_ret,
                      "series": to_normalized_points(bench)},
        "excess_return": round(p_ret - b_ret, 6) if (p_ret is not None and b_ret is not None) else None,
        "adjusted": all(x.get("adjusted") for x in out) and b_adj,
    }
