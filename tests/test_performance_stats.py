from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.services.freshness import TAIPEI
from app.trading.performance_stats import RealizedEvent, loss_streaks, summarize_realized_pnl, summarize_returns


def test_golden_return_series():
    stats = summarize_returns([-0.10, 0.20, -0.10, -0.10])
    assert stats['trades'] == 4 and stats['win_rate'] == 0.25
    assert stats['expectancy'] == pytest.approx(-0.025)
    assert stats['cumulative_return'] == pytest.approx(-0.1252)
    assert stats['max_drawdown'] == pytest.approx(0.19)
    assert stats['current_drawdown'] == pytest.approx(0.19)
    assert stats['max_consecutive_losses'] == 2 and stats['current_consecutive_losses'] == 2
    assert stats['profit_factor'] == pytest.approx(0.2 / 0.3)
    assert stats['avg_win'] == pytest.approx(0.2) and stats['avg_loss'] == pytest.approx(-0.1)


def test_first_loss_counts_and_drawdown_recovers():
    stats = summarize_returns([-0.05, 0.10, 0.10])
    assert stats['max_drawdown'] == pytest.approx(0.05)
    assert stats['current_drawdown'] == 0
    assert stats['current_consecutive_losses'] == 0 and stats['max_consecutive_losses'] == 1


def test_empty_and_one_sided_series():
    empty = summarize_returns([])
    assert empty['trades'] == 0 and empty['win_rate'] is None and empty['max_drawdown'] is None
    assert empty['max_consecutive_losses'] == 0 and empty['profit_factor_status'] == 'no_trades'
    assert summarize_returns([0.1, 0.2])['profit_factor_status'] == 'no_losses'
    assert summarize_returns([0.1, 0.2])['profit_factor'] is None
    assert summarize_returns([-0.1])['profit_factor'] == 0
    assert summarize_returns([0.0, 0.0])['profit_factor_status'] == 'all_flat'


def test_breakeven_ends_a_streak():
    assert loss_streaks([-1, -1, 0, -1]) == (2, 1)


def test_capital_exhausted_and_invalid_inputs():
    stats = summarize_returns([0.1, -1.0])
    assert stats['max_drawdown'] == 1 and stats['capital_exhausted']
    for bad in ([float('nan')], [float('inf')], [-1.01], ['0.1']):
        with pytest.raises(ValueError):
            summarize_returns(bad)


def test_realized_pnl_merges_same_exit_time():
    t0 = datetime(2026, 12, 1, 13, 40, tzinfo=TAIPEI)
    events = [RealizedEvent(t0, Decimal('-500'), 'a'), RealizedEvent(t0, Decimal('600'), 'b'),
              RealizedEvent(t0 + timedelta(days=1), Decimal('-300'), 'c'),
              RealizedEvent(t0 + timedelta(days=2), Decimal('-200'), 'd')]
    stats = summarize_realized_pnl(events)
    assert stats['trades'] == 4 and stats['net_twd'] == '-400'
    assert stats['max_drawdown_twd'] == '500' and stats['current_drawdown_twd'] == '500'
    assert stats['max_consecutive_losing_exits'] == 2
    assert stats['max_consecutive_losses'] is None  # order inside one exit time is unknown
    assert stats['expectancy_twd'] == '-100.00'


def test_realized_pnl_first_loss_and_validation():
    t0 = datetime(2026, 12, 1, 13, 40, tzinfo=TAIPEI)
    stats = summarize_realized_pnl([RealizedEvent(t0, Decimal('-100'))])
    assert stats['max_drawdown_twd'] == '100' and stats['max_consecutive_losses'] == 1
    with pytest.raises(ValueError):
        summarize_realized_pnl([RealizedEvent(t0, Decimal('NaN'))])
    with pytest.raises(ValueError):
        summarize_realized_pnl([RealizedEvent(datetime(2026, 12, 1), Decimal('1'))])


def test_matches_day_trader_realized_drawdown():
    from app.day_trader.performance import metrics_for_rows
    t0 = datetime(2026, 12, 1, 10, tzinfo=TAIPEI)
    pnls = ['120', '-300', '-50', '400', '-700', '10']
    rows = [{'exit_end': (t0 + timedelta(minutes=5 * i)).isoformat(),
             'tick_costs_by_slippage_bps': {'5': {'net_twd': p}}} for i, p in enumerate(pnls)]
    old = metrics_for_rows(rows, '5')
    new = summarize_realized_pnl([RealizedEvent(t0 + timedelta(minutes=5 * i), Decimal(p)) for i, p in enumerate(pnls)])
    assert new['max_drawdown_twd'] == old['max_realized_drawdown_twd']
    assert new['net_twd'] == old['net_twd'] and new['wins'] == old['wins']


def test_profit_factor_overflow_is_rejected():
    with pytest.raises(ValueError):
        summarize_returns([1., -1e-310])
