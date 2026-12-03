from dataclasses import replace
from decimal import Decimal

from app.day_trader.atr_exits import compare_atr_exit_modes, compare_atr_exits
from tests.test_holding_periods import sample


def _bars_after_rally():
    bars = sample()
    # High 105 raises the 1 ATR stop above 102, but not the 3 ATR target.
    bars[21] = replace(bars[21], open=100, high=105, low=99, close=104)
    for i in range(22, len(bars)):
        bars[i] = replace(bars[i], open=104, high=104.5, low=103.5, close=104)
    return bars


def _paired(bars):
    fixed, trailing = compare_atr_exit_modes("2330.TW", bars)
    return fixed["variants"]["1/3"][0], trailing["variants"]["1/3"][0]


def test_trailing_stop_does_not_apply_to_bar_that_raised_it():
    bars = _bars_after_rally()
    fixed, trailing = _paired(bars)
    assert fixed["exit_reason"] == trailing["exit_reason"] == "timeout"
    assert fixed["exit_end"] == trailing["exit_end"] == bars[-1].timestamp.isoformat()
    assert Decimal(trailing["stop_price"]) == 105 - Decimal(trailing["atr"])
    assert Decimal(str(bars[21].low)) < Decimal(trailing["stop_price"])
    assert trailing["initial_stop_price"] == fixed["stop_price"]
    assert trailing["fixed_atr_net_twd"] == fixed["net_twd"] == trailing["net_twd"]


def test_lower_high_cannot_loosen_the_raised_stop():
    bars = _bars_after_rally()
    # Falls through the stop based on high 105, but not one based on 104.5.
    bars[23] = replace(bars[23], low=102.6)
    fixed, trailing = _paired(bars)
    assert fixed["exit_reason"] == "timeout"
    assert trailing["exit_reason"] == "stop"
    assert trailing["exit_price"] == trailing["stop_price"]
    assert trailing["exit_end"] == bars[23].timestamp.isoformat()
    assert Decimal(trailing["net_twd"]["10"]) < Decimal(trailing["net_twd"]["0"])


def test_gap_below_raised_stop_gets_worse_open_even_when_target_also_touched():
    bars = _bars_after_rally()
    bars[22] = replace(bars[22], open=101, low=100, high=108, close=104)
    fixed, trailing = _paired(bars)
    assert fixed["exit_reason"] == "target"
    assert trailing["exit_reason"] == "stop_open"
    assert trailing["exit_price"] == "101"
    assert Decimal(trailing["exit_price"]) < Decimal(trailing["stop_price"])


def test_dual_touch_after_an_inside_open_prioritizes_active_stop():
    bars = _bars_after_rally()
    bars[22] = replace(bars[22], low=102, high=109)
    fixed, trailing = _paired(bars)
    assert fixed["exit_reason"] == "target"
    assert trailing["exit_reason"] == "stop"
    assert trailing["exit_price"] == trailing["stop_price"]
    assert trailing["exit_end"] == bars[22].timestamp.isoformat()


def test_paired_reports_share_entry_target_costs_and_exclusions():
    bars = _bars_after_rally()
    fixed, trailing = compare_atr_exit_modes("2330.TW", bars)
    assert fixed == compare_atr_exits("2330.TW", bars)
    assert trailing["tradable"] is False
    assert len(fixed["variants"]) == len(trailing["variants"]) == 9
    for key in fixed["variants"]:
        base, = fixed["variants"][key]
        row, = trailing["variants"][key]
        for field in ("signal_end", "entry_bar_end", "entry_price", "atr", "target_price",
                      "baseline_60m_net_twd"):
            assert row[field] == base[field]
        assert row["fixed_atr_net_twd"] == base["net_twd"]

    bars[-1] = replace(bars[-1], volume=0)
    for mode in compare_atr_exit_modes("2330.TW", bars):
        assert mode["illiquid"] == 1
        assert not any(mode["variants"].values())
