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


REGISTERED_STOCKS = ("2002.TW", "2303.TW", "2330.TW")


def is_registered_v2(report):
    """Only the pre-registered run: fixed recipe and every stock over the gate."""
    from scripts.report_cross_symbol_evidence import (DEFAULT_MIN_TEST_FOLDS, DEFAULT_MIN_TEST_TRADES,
                                                      V2_REGISTERED)
    from app.day_trader.walk_forward import (DEFAULT_MIN_TRAIN_TRADES, DEFAULT_TEST_SESSIONS,
                                             DEFAULT_TRAIN_SESSIONS)
    recipe = report.get("evidence", {}).get("recipe", {})
    expected = {"symbols": V2_REGISTERED["symbols"], "months": V2_REGISTERED["months"],
                "train_sessions": DEFAULT_TRAIN_SESSIONS, "test_sessions": DEFAULT_TEST_SESSIONS,
                "min_train_trades": DEFAULT_MIN_TRAIN_TRADES, "min_test_folds": DEFAULT_MIN_TEST_FOLDS,
                "min_test_trades": DEFAULT_MIN_TEST_TRADES, "peer_rule": "pooled"}
    coverage = report.get("test_coverage_by_symbol") or {}
    return (report.get("status") == "descriptive_report_ready" and recipe == expected
            and all(isinstance(coverage.get(s), dict)
                    and coverage[s].get("evaluated_folds", 0) >= DEFAULT_MIN_TEST_FOLDS
                    and coverage[s].get("matched_test_trades", 0) >= DEFAULT_MIN_TEST_TRADES
                    for s in REGISTERED_STOCKS))


def reading(deltas):
    if len(deltas) != len(REGISTERED_STOCKS) or any(d is None for d in deltas):
        return "無法判讀（有股票沒有配對交易）"
    if all(d > 0 for d in deltas):
        return "三檔方向一致改善（描述性），值得另做獨立驗證"
    if all(d <= 0 for d in deltas):
        return "未觀察到相對 baseline 的改善"
    return "結果不一致，未建立跨股票改善證據"


def render(report):
    if not is_registered_v2(report):
        return "此報告不是事先登記且達標的 v2 報告，不列績效。\n"
    pooled = report["out_of_sample"]["pooled_out_of_sample_by_symbol"]
    if sorted(pooled) != list(REGISTERED_STOCKS):
        return "v2 報告缺少登記股票的結果，不作判讀。\n"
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
        if RANKING_BPS not in row["net_delta_twd_by_slippage_bps"]:
            primary.append(None)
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
