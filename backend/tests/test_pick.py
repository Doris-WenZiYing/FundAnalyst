"""實戰選股純計算測試（不需網路）：python -m pytest tests -q"""
import pandas as pd

from calculators import pick_engine as E


def _df(rows):
    base = {k: 10.0 for k in E.IND}
    return pd.DataFrame([{**base, **r} for r in rows])


def test_percentile_single_stock_is_50_not_100():
    p = E.percentile(pd.Series([5.0]), higher=True)
    assert p.iloc[0] == 50


def test_percentile_direction():
    p = E.percentile(pd.Series([1.0, 2.0, 3.0, 4.0]), higher=False)   # 越低越好
    assert p.iloc[0] > p.iloc[3]


def test_small_industry_compared_with_all():
    rows = [{"stock_id": f"{i}", "industry": "半導體業", "roe": float(i)} for i in range(5)]
    rows.append({"stock_id": "x", "industry": "航運業", "roe": 99.0})
    s = E.score(_df(rows))
    x = s[s.stock_id == "x"].iloc[0]
    assert x["peer_group"] == "全部成分股" and x["peer_size"] == 6
    assert x["總分"] < 100                                 # 不再因為單獨一檔而滿分
    assert s[s.stock_id == "0"].iloc[0]["peer_group"] == "半導體業"


def test_choose_picks_no_duplicates_and_value_check():
    cand = pd.DataFrame([
        {"stock_id": "A", "獲利能力": 90, "成長能力": 90, "財務穩健": 90, "價值評估": 90},
        {"stock_id": "B", "獲利能力": 50, "成長能力": 80, "財務穩健": 95, "價值評估": 30},
        {"stock_id": "C", "獲利能力": 40, "成長能力": 20, "財務穩健": 60, "價值評估": 70},
        {"stock_id": "D", "獲利能力": 30, "成長能力": 10, "財務穩健": 99, "價值評估": 10},
    ])
    for k in ("roe", "roa", "operating_margin", "revenue_growth", "eps_growth", "ni_growth",
              "debt_ratio", "current_ratio", "pbr"):
        cand[k] = 1.0
    picks = [row["stock_id"] for _, row, _ in E.choose_picks(cand)]
    assert picks == ["A", "B", "C"]                       # D 財務穩健最高但估值 < 50


def test_tie_break_by_roe():
    cand = pd.DataFrame([
        {"stock_id": "A", "獲利能力": 80, "成長能力": 1, "財務穩健": 1, "價值評估": 60, "roe": 10.0},
        {"stock_id": "B", "獲利能力": 80, "成長能力": 2, "財務穩健": 2, "價值評估": 60, "roe": 20.0},
    ])
    for k in ("roa", "operating_margin", "revenue_growth", "eps_growth", "ni_growth",
              "debt_ratio", "current_ratio", "pbr"):
        cand[k] = 1.0
    assert E.choose_picks(cand)[0][1]["stock_id"] == "B"


def test_expected_quarters_before_q3_deadline():
    from datetime import date
    q = E.expected_quarters(date(2026, 11, 9))
    assert q[0] == (2026, 2) and q[-1] == (2024, 3)


# ── 原版（v1）───────────────────────────────────
def test_v1_single_stock_industry_scores_100():
    rows = [{"stock_id": f"{i}", "industry": "半導體業", "roe": float(i)} for i in range(5)]
    rows.append({"stock_id": "x", "industry": "航運業", "roe": 1.0})
    s = E.score(_df(rows), "v1")
    x = s[s.stock_id == "x"].iloc[0]
    assert x["peer_group"] == "航運業" and x["peer_size"] == 1
    assert x["總分"] == 100                                # 原版：只跟自己比，每項都是第一名


def test_v1_picks_top3_by_total():
    cand = pd.DataFrame([{"stock_id": s, "總分": t} for s, t in (("A", 90), ("B", 80), ("C", 70), ("D", 60))])
    picks = E.choose_picks_v1(cand)
    assert [r["stock_id"] for _, r, _ in picks] == ["A", "B", "C"]
    assert picks[0][0]["title"] == "總分第 1 名"


def test_methods_listed():
    assert set(E.METHODS) == {"v1", "v2"}
