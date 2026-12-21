"""Pre-registered v2 reading (docs/DAY_TRADER_INTEGRATION.md, 2026-12-21).

Only for a v2 (peer_rule=pooled) report that reached descriptive_report_ready.
Main metric: each stock's net_delta_twd_by_slippage_bps at the ranking
slippage (selected exit minus baseline). Absolute net P&L and every slippage
case are always shown; no case is chosen afterwards. Descriptive only.
"""
import argparse
from decimal import Decimal
import json
from pathlib import Path

from app.day_trader.walk_forward import RANKING_BPS


def reading(deltas):
    if any(d is None for d in deltas):
        return "無法判讀（有股票沒有配對交易）"
    if all(d > 0 for d in deltas):
        return "三檔方向一致改善（描述性），值得另做獨立驗證"
    if all(d <= 0 for d in deltas):
        return "未觀察到相對 baseline 的改善"
    return "結果不一致，未建立跨股票改善證據"


def render(report):
    if report.get("status") != "descriptive_report_ready" or report["evidence"]["recipe"].get("peer_rule") != "pooled":
        return "此報告不是達標的 v2 報告，不列績效。\n"
    pooled = report["out_of_sample"]["pooled_out_of_sample_by_symbol"]
    lines = ["## v2 事先登記的判讀（描述性，非交易建議）", "",
             f"主要指標：滑價每邊 {RANKING_BPS} bps 時，選出的出場方式減 baseline 的淨損益（新台幣）。", "",
             "| 股票 | 滑價 bps | 交易筆數 | 選出方式淨損益 | baseline 淨損益 | 差額 |",
             "| --- | ---: | ---: | ---: | ---: | ---: |"]
    primary = []
    for symbol in sorted(pooled):
        row = pooled[symbol]
        for bps in sorted(row["net_delta_twd_by_slippage_bps"], key=int):
            sel, base = row["selected"][bps], row["baseline"][bps]
            delta = row["net_delta_twd_by_slippage_bps"][bps]
            mark = "（主要）" if bps == RANKING_BPS else ""
            lines.append(f"| {symbol} | {bps}{mark} | {sel['trades']} | {sel['net_twd']} | {base['net_twd']} | {delta} |")
            if bps == RANKING_BPS:
                primary.append(None if delta is None else Decimal(delta))
    lines += ["", f"**依登記規則判讀：{reading(primary)}。**",
              "相對 baseline 改善可能只是虧損較少，請一併看絕對淨損益。"]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args(argv)
    print(render(json.loads(args.evidence.read_text(encoding="utf-8"))), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
