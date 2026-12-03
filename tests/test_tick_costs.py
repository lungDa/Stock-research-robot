from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from app.day_trader.atr_exits import compare_atr_exit_modes
from app.day_trader.holding_periods import compare_holding_periods
from app.day_trader.replay import breakout_outcomes
from app.day_trader.tick_costs import adverse_tick_price, round_trip_tick_costs, stock_tick
from tests.test_holding_periods import sample

OLD = date(2027, 7, 4)
NEW = date(2027, 7, 5)


@pytest.mark.parametrize("price, buy, sell", [
    ("9.999", "10", "9.99"),
    ("10.001", "10.05", "10"),
    ("49.999", "50", "49.95"),
    ("50.001", "50.10", "50"),
    ("99.999", "100", "99.90"),
    ("100.001", "100.50", "100"),
    ("499.99", "500", "499.50"),
    ("500.01", "501", "500"),
    ("999.9", "1000", "999"),
    ("1000.1", "1005", "1000"),
])
def test_adverse_rounding_across_bands(price, buy, sell):
    px = Decimal(price)
    bought = adverse_tick_price(px, "BUY", OLD)
    sold = adverse_tick_price(px, "SELL", OLD)
    assert bought == Decimal(buy)
    assert sold == Decimal(sell)
    assert bought >= px >= sold
    for result in (bought, sold):
        assert result % stock_tick(result, OLD) == 0


@pytest.mark.parametrize("symbol", ["2330.TW", "6488.TWO"])
def test_reform_selects_taiwan_trading_date(symbol):
    before = datetime(2027, 7, 4, 15, 59, tzinfo=timezone.utc)
    after = datetime(2027, 7, 4, 16, 0, tzinfo=timezone.utc)
    assert stock_tick("1000", OLD) == 5
    assert stock_tick("1000", NEW) == 1
    assert round_trip_tick_costs(symbol, before, 1001, 1004, 1000)["0"]["buy_price"] == "1005"
    new = round_trip_tick_costs(symbol, after, 1001, 1004, 1000)["0"]
    assert (new["buy_price"], new["sell_price"]) == ("1001", "1004")


def test_cost_components_recomputed_after_tick_rounding():
    ts = sample()[21].timestamp
    costs = round_trip_tick_costs("2330.TW", ts, "99.95", "100.01", 1000)
    zero = costs["0"]
    for key, expected in dict(buy_price="100", sell_price="100", gross_twd="0",
                              commission_twd="286", sell_tax_twd="300", net_twd="-586",
                              if_day_trade_eligible_sell_tax_twd="150",
                              if_day_trade_eligible_net_twd="-436").items():
        assert Decimal(zero[key]) == Decimal(expected)
    ten = costs["10"]
    assert Decimal(ten["buy_price"]) == Decimal("100.5")
    assert Decimal(ten["sell_price"]) == Decimal("99.9")
    assert Decimal(ten["net_twd"]) < Decimal(zero["net_twd"])


def test_minimum_costs_and_no_improved_fill_at_floor():
    ts = sample()[21].timestamp
    costs = round_trip_tick_costs("2330.TW", ts, "0.01", "0.01", 1000)
    assert costs["0"]["commission_twd"] == "40"
    assert costs["5"] == costs["10"] == {"status": "no_adverse_sell_tick"}


def test_tax_sensitivity_ends_on_taiwan_statutory_date():
    last = datetime(2027, 12, 31, 15, 59, tzinfo=timezone.utc)
    after = datetime(2027, 12, 31, 16, tzinfo=timezone.utc)
    for date_time, eligible_case in ((last, True), (after, False)):
        row = round_trip_tick_costs("2330.TW", date_time, 100, 100, 1000)["0"]
        assert ("if_day_trade_eligible_net_twd" in row) is eligible_case
        assert row["sell_tax_twd"] == "300"


def test_reject_invalid_or_unknown_scope():
    with pytest.raises(ValueError):
        stock_tick("NaN", OLD)
    with pytest.raises(ValueError):
        adverse_tick_price("100", "UNKNOWN", OLD)
    with pytest.raises(ValueError):
        round_trip_tick_costs("2330.TW", datetime(2026, 5, 1), 100, 100, 1000)
    ts = datetime(2026, 5, 1, tzinfo=timezone.utc)
    assert round_trip_tick_costs("AAPL", ts, 100, 100, 1000) is None
    assert round_trip_tick_costs("2330", ts, 100, 100, 1000) is None
    assert round_trip_tick_costs("2330.TW", ts.replace(year=2016), 100, 100, 1000) is None


def test_matched_tick_costs_in_existing_reports():
    bars = sample()
    symbol = "2330.TW"
    baseline, = compare_holding_periods(symbol, bars)["horizons"]["60"]
    fixed, trailing = compare_atr_exit_modes(symbol, bars)
    for key in fixed["variants"]:
        fixed_row, = fixed["variants"][key]
        trail_row, = trailing["variants"][key]
        for bps in ("0", "5", "10"):
            assert fixed_row["baseline_60m_tick_net_twd"][bps] == (
                baseline["tick_costs_by_slippage_bps"][bps]["net_twd"])
            assert trail_row["fixed_atr_tick_net_twd"][bps] == (
                fixed_row["tick_costs_by_slippage_bps"][bps]["net_twd"])
    next_bar, = breakout_outcomes(symbol, bars)["trades"]
    assert "tick_costs_by_slippage_bps" in next_bar
    assert fixed["tradable"] is trailing["tradable"] is False
