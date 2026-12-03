from dataclasses import replace
from decimal import Decimal

import pytest

from app.day_trader.atr_exits import compare_atr_exits, wilder_atr
from app.day_trader.holding_periods import compare_holding_periods
from tests.test_holding_periods import sample


def trade(bars, key="1/1.5"):
    result = compare_atr_exits("2330.TW", bars)
    assert result["tradable"] is False
    outcome, = result["variants"][key]
    return outcome


def test_true_range_includes_gap_and_wilder_smoothing():
    bars = sample()[:15]
    bars[-1] = replace(bars[-1], open=108, high=110, low=107, close=109)
    series = list(wilder_atr(bars))
    assert series[:13] == [None] * 13
    assert series[13] == Decimal(2)
    assert series[14] == Decimal(36) / 14


def test_all_variants_use_same_signal_and_fixed_horizon_baseline():
    bars = sample()
    result = compare_atr_exits("2330.TW", bars)
    assert len(result["variants"]) == 9
    expected, = compare_holding_periods("2330.TW", bars)["horizons"]["60"]
    for rows in result["variants"].values():
        outcome, = rows
        assert outcome["signal_end"] == expected["signal_end"]
        assert outcome["exit_end"] == expected["exit_end"]
        assert outcome["exit_reason"] == "timeout"
        assert outcome["baseline_60m_net_twd"] == outcome["net_twd"] == expected["net_twd"]
        assert Decimal(outcome["net_twd"]["10"]) < Decimal(outcome["net_twd"]["0"])


def test_dual_touch_stops_first_and_future_bars_cannot_change_levels():
    bars = sample()
    original = trade(bars)
    bars[22] = replace(bars[22], high=110, low=90)
    changed = trade(bars)
    assert changed["exit_reason"] == "stop"
    assert changed["exit_price"] == changed["stop_price"]
    assert changed["exit_end"] == bars[22].timestamp.isoformat()
    for key in ("signal_end", "atr", "entry_price", "stop_price", "target_price"):
        assert changed[key] == original[key]


@pytest.mark.parametrize("open_, high, low, close, reason, expected", [
    (95, 110, 93, 100, "stop_open", "95"),
    (110, 111, 90, 100, "target_open", "target_price"),
    (100, 105, 99, 104, "target", "target_price"),
])
def test_open_events_precede_intrabar_ambiguity(open_, high, low, close, reason, expected):
    bars = sample()
    bars[22] = replace(bars[22], open=open_, high=high, low=low, close=close)
    outcome = trade(bars)
    assert outcome["exit_reason"] == reason
    assert outcome["exit_price"] == outcome.get(expected, expected)


def test_incomplete_and_zero_volume_windows_skip_all_pairs():
    bars = sample()
    incomplete = compare_atr_exits("2330.TW", bars[:-1])
    assert incomplete["incomplete"] == 1
    bars[-1] = replace(bars[-1], volume=0)
    illiquid = compare_atr_exits("2330.TW", bars)
    assert illiquid["illiquid"] == 1
    assert not any(incomplete["variants"].values())
    assert not any(illiquid["variants"].values())


def test_unusable_stop_excludes_signal_from_every_pair():
    bars = sample()
    bars[21] = replace(bars[21], open=1, high=1, low=1, close=1)
    result = compare_atr_exits("2330.TW", bars)
    assert result["unusable_atr"] == 1
    assert not any(result["variants"].values())


def test_nonconsecutive_input_is_rejected():
    bars = sample()
    with pytest.raises(ValueError, match="consecutive"):
        compare_atr_exits("2330.TW", bars[:22] + bars[23:])
