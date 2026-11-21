"""
pick_stocks.py — 實戰選股（命令列版）

放在 backend/tools/，在 backend 資料夾執行：
    python tools/pick_stocks.py                     # 選股（選股日預設 2026-11-09）
    python tools/pick_stocks.py --date 2026-11-09
    python tools/pick_stocks.py --method v1         # 原版：總分前三名
    python tools/pick_stocks.py --method v2         # 新版：獲利、成長、穩健價值代表股（預設）
    python tools/pick_stocks.py --fill-close        # 收盤後補選股日收盤價

規則與計算都在 calculators/pick_engine.py（網站「實戰選股」頁共用同一份）。
結果存在 backend/picks/，網站打開「實戰選股」頁就看得到，也能看兩週後的報酬率。
"""

import argparse
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from calculators import pick_engine as E    # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="2026-11-09")
    ap.add_argument("--etf", default=E.DEFAULT_ETF)
    ap.add_argument("--method", default=E.DEFAULT_METHOD, choices=list(E.METHODS))
    ap.add_argument("--fill-close", action="store_true")
    a = ap.parse_args()

    if a.fill_close:
        d = E.fill_close(f"{a.date}_{a.method}")
        for p in d["picks"]:
            print(f"{p['stock_id']} {p['name']} {a.date} 收盤 {p['pick_close']}")
        return

    pick = datetime.strptime(a.date, "%Y-%m-%d").date()
    print(f"選股日 {pick}｜母體 {a.etf}｜{E.METHODS[a.method]}")
    res = E.run_pick(pick, a.etf, method=a.method,
                     progress=lambda i, n, sid, name: print(f"  [{i:2d}/{n}] {sid} {name}      ", end="\r"))
    path = E.save(res)
    c = res["counts"]
    print(f"\n\n第一階段通過 {c['stage1_passed']} / {c['universe']} 檔，第三階段通過 {c['stage3_passed']} 檔"
          f"（財報 {res['fiscal_years'][0]}–{res['fiscal_years'][1]}，季報 {res['quarters'][0]}–{res['quarters'][-1]}）")

    for stage, title in ((1, "第一階段排除"), (3, "第三階段排除")):
        ex = [s for s in res["stocks"] if s["stage"] == stage]
        if ex:
            print(f"\n{title}：")
            for s in ex:
                print(f"  {s['stock_id']} {s['name']}：{'；'.join(s['exclude'])}")

    print("\n總分前 10 名：")
    print(f"  {'名次':>4} {'代號':<6}{'名稱':<8}{'比較對象':<12}{'總分':>6}" + "".join(f"{d:>7}" for d in E.DIMENSIONS))
    for s in [x for x in res["stocks"] if x["rank"]][:10]:
        dims = "".join(f"{(s[d] if s[d] is not None else float('nan')):7.1f}" for d in E.DIMENSIONS)
        print(f"  {s['rank']:>4} {s['stock_id']:<6}{s['name']:<8}{s['peer_group']:<12}{s['總分']:6.1f}{dims}")

    print("\n★ 入選三檔")
    for p in res["picks"]:
        close = p["pick_close"] if p["pick_close"] is not None else f"尚未收盤，參考 {p['ref_close_date']} 收盤 {p['ref_close']}"
        print(f"  {p['slot']}. {p['title']}：{p['stock_id']} {p['name']}（選股日收盤 {close}）")
        print(f"     {p['reason']}")
        if p["warn"]:
            print(f"     風險提醒：{'；'.join(p['warn'])}")
        print(f"     重大訊息檢查：{p['mops_news']}")
    print(f"\n已存檔：{path}")
    print("網站「實戰選股」頁可以看完整結果與報酬率追蹤。")


if __name__ == "__main__":
    main()
