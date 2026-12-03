from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.day_trader.performance import summarize_exit_performance

START = datetime(2024, 4, 1, 1, tzinfo=timezone.utc)


def _row(index, pnl, *, exit_index=None):
    signal = START + timedelta(minutes=5 * index)
    end = START + timedelta(minutes=5 * (exit_index if exit_index is not None else index + 12))
    return {
        "signal_end": signal.isoformat(),
        "exit_end": end.isoformat(),
        "tick_costs_by_slippage_bps": {
            key: {"status": "modeled", "net_twd": str(pnl - int(key)),
                  "if_day_trade_eligible_net_twd": str(pnl + 999)}
            for key in ("0", "5", "10")
        },
    }


def _summary(next_bar, holding=None, fixed=None, trailing=None):
    return summarize_exit_performance(
        {"trades": next_bar},
        {"horizons": {"60": next_bar if holding is None else holding}},
        {"variants": {"1/2": next_bar if fixed is None else fixed}},
        {"variants": {"1/2": next_bar if trailing is None else trailing}},
    )


def _next(report, bps="0"):
    return report["by_slippage_bps_per_side"][bps]["next_bar"]


def test_exact_statistics_use_standard_tax_and_count_flat_in_win_rate():
    rows = [_row(i, pnl) for i, pnl in enumerate((100, -40, -30, 0, 20))]
    report = _summary(rows)
    assert not report["tradable"] and report["tax_scenario"] == "standard_stock"
    m = _next(report)
    assert (m["trades"], m["wins"], m["losses"], m["breakeven"]) == (5, 2, 2, 1)
    assert Decimal(m["net_twd"]) == 50
    assert Decimal(m["win_rate"]) == Decimal("0.4")
    assert Decimal(m["expectancy_twd_per_trade"]) == 10
    assert m["profit_factor"] == "1.714286"
    assert m["profit_factor_status"] == "defined"
    assert Decimal(m["max_realized_drawdown_twd"]) == 70
    assert Decimal(_next(report, "10")["net_twd"]) == 0


def test_drawdown_uses_exit_time_and_batches_equal_times():
    rows = [_row(0, 100, exit_index=12), _row(1, -70, exit_index=13),
            _row(2, 65, exit_index=13), _row(3, -20, exit_index=14)]
    rows[2]["exit_end"] = datetime.fromisoformat(rows[2]["exit_end"]).astimezone(
        timezone(timedelta(hours=8))).isoformat()
    assert _summary(rows) == _summary(list(reversed(rows)))
    assert Decimal(_next(_summary(rows))["max_realized_drawdown_twd"]) == 25


def test_same_intersection_for_all_strategies_and_slippage():
    a, b, c, d = [_row(i, i + 10) for i in range(4)]
    unmodeled = _row(2, 999)
    unmodeled["tick_costs_by_slippage_bps"]["10"] = {"status": "no_adverse_sell_tick"}
    result = _summary([a, b, c], holding=[a, c, d], fixed=[a, b, c], trailing=[a, b, unmodeled])
    assert result["cohort"] == {
        "candidate_signals": 4, "missing_strategy": 2, "unmodeled_costs": 1,
        "matched_signals": 1, "signal_ends_utc": [a["signal_end"]],
    }
    for bps, panel in result["by_slippage_bps_per_side"].items():
        assert all(m["trades"] == 1 and Decimal(m["net_twd"]) == 10 - int(bps)
                   for m in panel.values())


@pytest.mark.parametrize("pnl, status, factor, drawdown", [
    ([10, 50], "no_losses", None, 0),
    ([-10, -50], "defined", "0.000000", 60),
    ([0, 0], "all_flat", None, 0),
    ([], "no_trades", None, None),
])
def test_profit_factor_and_drawdown_edge_cases(pnl, status, factor, drawdown):
    m = _next(_summary([_row(i, amount) for i, amount in enumerate(pnl)]))
    assert m["profit_factor_status"] == status
    assert m["profit_factor"] == factor
    assert (None if m["max_realized_drawdown_twd"] is None else
            Decimal(m["max_realized_drawdown_twd"])) == drawdown
    if not pnl:
        assert m["win_rate"] is None and m["expectancy_twd_per_trade"] is None


def test_missing_cost_data_does_not_fall_back_to_old_continuous_price_pnl():
    row = _row(0, 100)
    row["net_twd"] = "100"
    del row["tick_costs_by_slippage_bps"]
    report = _summary([row])
    assert report["cohort"]["unmodeled_costs"] == 1
    assert _next(report)["trades"] == 0


def test_duplicate_signal_rejected_even_with_different_timezone_offsets():
    a, b = _row(0, 100), _row(1, 200)
    b["signal_end"] = datetime.fromisoformat(a["signal_end"]).astimezone(
        timezone(timedelta(hours=8))).isoformat()
    with pytest.raises(ValueError, match="duplicate"):
        _summary([a, b])
