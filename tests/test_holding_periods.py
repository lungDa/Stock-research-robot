from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.day_trader.holding_periods import compare_holding_periods
from app.day_trader.signals import Bar
from app.services.freshness import TAIPEI


def sample():
    start = datetime(2024, 4, 1, 9, 10, tzinfo=TAIPEI)
    return [Bar(start + timedelta(minutes=5*i), 100, 101, 99, 100, 100)
            if i != 20 else Bar(start + timedelta(minutes=5*i), 100, 103, 99, 102, 200)
            for i in range(33)]


def test_identical_signals_and_horizon_costs():
    result = compare_holding_periods('2330.TW', sample())
    assert result['tradable'] is False
    for horizon, trades in result['horizons'].items():
        assert len(trades) == 1
        trade = trades[0]
        assert datetime.fromisoformat(trade['exit_end']) - datetime.fromisoformat(
            trade['signal_end']) == timedelta(minutes=int(horizon))
        assert Decimal(trade['net_twd']['10']) < Decimal(trade['net_twd']['0']) < 0


def test_incomplete_window_excluded_from_all_horizons():
    result = compare_holding_periods('2330.TW', sample()[:-1])
    assert result['incomplete'] == 1
    assert all(not trades for trades in result['horizons'].values())


def test_gap_rejected():
    with pytest.raises(ValueError, match='consecutive'):
        compare_holding_periods('2330.TW', sample()[:22] + sample()[23:])
