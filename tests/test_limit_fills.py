"""Daily price limits in the swing backtest: what cannot trade must not fill."""
import json
from datetime import date
from decimal import Decimal

import pandas as pd
import pytest

from app.services.defensive_model import BacktestRiskPolicy, backtest
from app.services.freshness import TAIPEI
from app.services.limit_fills import limit_prices, opening_states, without_limits

DAY = date(2026, 3, 2)


@pytest.mark.parametrize('reference, kind, down, up', [
    # Hand-calculated: reference x 0.9 rounded up / x 1.1 rounded down, on the target price's tick.
    ('100', 'STOCK', '90', '110'),
    ('95.3', 'STOCK', '85.8', '104.5'),      # 104.83 -> tick 0.5 above 100
    ('46.35', 'STOCK', '41.75', '50.9'),     # 41.715 -> 0.05 grid; 50.985 -> 0.1 grid
    ('9.55', 'STOCK', '8.6', '10.5'),        # 8.595 -> 0.01 grid; 10.505 -> 0.05 grid
    ('1005', 'STOCK', '905', '1105'),        # 904.5 -> 1 grid; 1105.5 -> 5 grid
    ('48.17', 'ETF', '43.36', '52.95'),      # 43.353 -> 0.01 grid; 52.987 -> 0.05 grid
])
def test_limit_prices_match_hand_calculation(reference, kind, down, up):
    assert limit_prices(reference, kind, DAY) == (Decimal(down), Decimal(up))


def _states(rows, events=(), kind='STOCK', days=None):
    raw = [{'date': day, 'open': o, 'close': c} for day, o, c in rows]
    return opening_states(days or [row['date'] for row in raw], raw, list(events), kind)


def test_states_use_only_the_session_just_before():
    rows = [('2026-03-02', 100, 100), ('2026-03-03', 110, 108), ('2026-03-04', 97.2, 99),
            ('2026-03-05', 99, 100), ('2026-03-06', 112, 100)]
    assert _states(rows) == ['unknown', 'up', 'down', 'open', 'unknown']
    # A missing session leaves the next one unjudged instead of reaching further back.
    days = ['2026-03-02', '2026-03-03', '2026-03-04']
    assert _states([rows[0], rows[2]], days=days) == ['unknown'] * 3
    # Later rows never change an earlier state.
    assert _states(rows[:3]) == _states(rows)[:3]


def test_ex_date_uses_the_reference_price_of_the_event():
    rows = [('2026-03-02', 100, 100), ('2026-03-03', 90, 91)]
    assert _states(rows)[1] == 'down'
    event = {'date': '2026-03-03', 'before': 100, 'after': 91.234}
    assert _states(rows, [event])[1] == 'open'
    assert _states([rows[0], ('2026-03-03', 100, 100)], [event])[1] == 'up'   # 100.353 -> 100


def test_reference_price_is_not_rounded_before_the_limit():
    event = {'date': '2026-03-03', 'before': 10.5, 'after': 10.136}   # 11.1496 -> 11.10, not 11.15
    assert _states([('2026-03-02', 10.5, 10.5), ('2026-03-03', 11.10, 11)], [event])[1] == 'up'


def _prices(values):
    index = pd.bdate_range('2026-01-05', periods=len(values), tz=TAIPEI) + pd.Timedelta(9, unit='h')
    return pd.Series([float(v) for v in values], index=index)


def _buy(prices, *positions):
    return {prices.index[i] + pd.Timedelta(9, unit='h'):
            {'action': 'buy', 'level': 2, 'benchmark': 'combined'} for i in positions}


def _run(prices, signals, states, end=-1, **extra):
    return backtest(prices, signals, prices.index[end], 1, 10, allow_missing_opens=True,
                    asset_type='STOCK', limit_states=states, **extra)


def test_buy_at_limit_up_is_void_and_a_later_signal_still_works():
    prices = _prices([100] * 30)
    states = ['open'] * 30
    states[1] = 'up'
    trial = _run(prices, _buy(prices, 0, 3), states)
    assert [trade['entry'] for trade in trial['trades']] == [prices.index[4].isoformat()]
    assert trial['limit_fills']['limit_up_entries'] == 1
    control = _run(prices, _buy(prices, 0, 3), without_limits(states))
    assert control['trades'][0]['entry'] == prices.index[1].isoformat()
    states[1] = 'down'   # Sellers are queueing: a buy fills.
    assert _run(prices, _buy(prices, 0), states)['summary']['count'] == 1


def test_sell_waits_through_limit_down_and_missing_opens_while_holding():
    values = [100.] * 40
    values[11:15] = [90, 81, float('nan'), 70]
    prices = _prices(values)
    states = ['open'] * 40
    states[11] = states[12] = 'down'
    states[13] = 'unknown'
    # The signal of day 11 would enter on day 12, while the first position is still unsold.
    trial = _run(prices, _buy(prices, 0, 11), states)
    assert len(trial['trades']) == 1
    trade = trial['trades'][0]
    assert trade['exit'] == prices.index[14].isoformat() and trade['holding_sessions'] == 13
    assert trade['return'] == pytest.approx(-.30)
    assert trial['limit_fills'] == {'limit_up_entries': 0, 'unknown_entries': 0, 'delayed_exits': 1,
                                    'delay_sessions': 3, 'open_positions': 0}
    assert _run(prices, _buy(prices, 0), without_limits(states))['trades'][0]['return'] == pytest.approx(-.10)


def test_unsold_position_is_reported_and_never_uses_later_prices():
    prices = _prices([100] * 30)
    states = ['open'] * 30
    states[11:14] = ['down'] * 3
    trial = _run(prices, _buy(prices, 0, 11), states, end=13)
    assert trial['trades'] == [] and trial['limit_fills']['open_positions'] == 1
    assert _run(prices, _buy(prices, 0), states)['trades'][0]['exit'] == prices.index[14].isoformat()
    assert _run(prices, _buy(prices, 0), states, end=5)['limit_fills']['open_positions'] == 1  # Not due yet.


def test_reduction_waits_and_merges_into_the_exit():
    prices = _prices([100, 100, 100, 90, 95, 97, 97])
    signals = _buy(prices, 0)
    stamp = [index + pd.Timedelta(9, unit='h') for index in prices.index]
    management = {stamp[2]: 'reduce', stamp[4]: 'exit'}
    states = ['open'] * 7
    states[3] = 'down'
    trade = _run(prices, signals, states, management=management)['trades'][0]
    assert trade['reduction'] == prices.index[4].isoformat()
    assert trade['return'] == pytest.approx((95 + 97) / 200 - 1)
    states[4] = states[5] = 'down'
    trial = _run(prices, signals, states, management=management)
    json.dumps(trial)   # Session positions are numpy integers; the API must get plain ones.
    assert trial['limit_fills']['delayed_exits'] == 1
    trade = trial['trades'][0]
    assert trade['reduction'] is None and trade['return'] == pytest.approx(-.03)


def test_risk_pause_counts_from_the_real_exit():
    prices = _prices([100.] * 11 + [90.] * 40)
    states = ['open'] * 51
    states[11] = states[12] = 'down'
    policy = BacktestRiskPolicy(max_consecutive_losses=1, cooldown_sessions=5)
    # Exit on 13, pause through 18: a signal of day 17 (entry 18) is paused, day 18 (entry 19) is not.
    trial = _run(prices, _buy(prices, 0, 17, 18), states, policy=policy)
    assert [trade['entry'] for trade in trial['trades']] == [prices.index[1].isoformat(),
                                                             prices.index[19].isoformat()]
    assert trial['risk_policy']['blocked_signals'] == 1


def test_states_must_match_the_sessions():
    prices = _prices([100] * 20)
    with pytest.raises(ValueError):
        _run(prices, _buy(prices, 0), ['open'] * 19)
    with pytest.raises(ValueError):
        _run(prices, _buy(prices, 0), ['locked'] * 20)


def test_report_applies_limits_and_shows_the_difference(monkeypatch):
    from datetime import datetime
    from app.db import put
    from app.services import defensive_swing as service

    now = datetime(2026, 11, 24, 19, tzinfo=TAIPEI)
    closes = pd.bdate_range(end=now.date(), periods=81, tz=TAIPEI)
    dates = closes.strftime('%Y-%m-%d')
    rows = [{'date': day, 'open': 100 + i, 'close': 100 + i} for i, day in enumerate(dates)]
    rows[61] = {'date': dates[61], 'open': 176, 'close': 176}   # 160 x 1.1 = limit-up
    rows[62:] = [{**row, 'open': 170, 'close': 170} for row in rows[62:]]
    history = {'rows': rows, 'raw_rows': rows, 'adjustment_events': []}
    monkeypatch.setattr(service, 'market_context', lambda *args: (
        {'defensive:adjusted:2317.TW': history}, now.date(), closes, {}))
    put(f'{service.RISK_SNAPSHOT}:session:{dates[60]}', {
        'verified': True, 'level': 3, 'session_date': dates[60],
        'observed_at': dates[60] + 'T18:25:00+08:00'})
    result = service.report('2317.TW', now)
    trial = result['backtests']['1']['10']
    assert result['limit_rules'] == 'daily_open_10pct'
    assert trial['summary']['count'] == 0 and trial['limit_fills']['limit_up_entries'] == 1
    assert trial['without_limit_rules']['trades'] == 1
    assert result['risk_policy_comparison']['fixed']['1']['10']['none']['net']['trades'] == 0
    assert any('幸存者偏誤' in text for text in result['limitations'])
    del history['raw_rows']
    result = service.report('2317.TW', now)
    assert result['limit_rules'] == 'unavailable'
    assert result['backtests']['1']['10']['summary']['count'] == 1
    assert any('未套用漲跌停' in text for text in result['limitations'])


def test_delisted_stock_closes_at_the_assumed_price_instead_of_vanishing():
    prices = _prices([100.] * 8 + [50., 40.])
    end = prices.index[-1] + pd.Timedelta(5, unit='D')
    states = ['open'] * 9 + ['down']
    signals = _buy(prices, 0)
    kept_out = backtest(prices, signals, end, 1, 10, allow_missing_opens=True, asset_type='STOCK', limit_states=states)
    assert kept_out['trades'] == [] and kept_out['limit_fills']['open_positions'] == 1
    args = dict(allow_missing_opens=True, asset_type='STOCK', limit_states=states,
                delisted_at=end - pd.Timedelta(1, unit='D'), final_price=40.)
    trial = backtest(prices, signals, end, 1, 10, **args)
    assert trial['trades'][0]['return'] == pytest.approx(-.6)
    assert trial['trades'][0]['exit_reason'] == 'delisted' and trial['limit_fills']['delisted_exits'] == 1
    assert trial['limit_fills']['open_positions'] == 0
    # An exit signal on the locked last day cannot sell either; the half sold earlier stays sold.
    stamp = [index + pd.Timedelta(9, unit='h') for index in prices.index]
    managed = backtest(prices, signals, end, 1, 10, management={stamp[7]: 'reduce', stamp[8]: 'exit'}, **args)
    assert managed['trades'][0]['return'] == pytest.approx((50 + 40) / 200 - 1)
    # Nobody knew of the delisting before it happened.
    early = backtest(prices, signals, prices.index[-1], 1, 10, **args)
    assert early['trades'] == [] and early['limit_fills']['open_positions'] == 1
    on_the_day = backtest(prices, signals, args['delisted_at'], 1, 10, **args)
    assert on_the_day['trades'] == trial['trades']
    # Halted to the end: the reduction never filled either, so all of it closes at the final price.
    gaps = prices.where(prices.index < prices.index[7])
    halted = backtest(gaps, signals, end, 1, 10, management={stamp[6]: 'reduce'},
                      **{**args, 'limit_states': ['open'] * 7 + ['unknown'] * 3})
    assert halted['trades'][0]['return'] == pytest.approx(-.6) and halted['trades'][0]['reduction'] is None
    with pytest.raises(ValueError):
        backtest(prices, signals, end, 1, 10, **{**args, 'final_price': None})


def test_survivorship_report_compares_with_and_without_delisted_stocks(tmp_path):
    import json
    from scripts.report_survivorship import report
    days = [day.strftime('%Y-%m-%d') for day in pd.bdate_range('2025-01-01', periods=90)]
    rising = [[day, 100 + i * .5, 100 + i * .5] for i, day in enumerate(days)]
    (tmp_path / '1111.json').write_text(json.dumps(rising))
    # Delisted while held; the code then trades again at another level, as another company.
    (tmp_path / '2222.json').write_text(json.dumps(rising[:75] + [[day, 900, 900] for day in days[80:]]))
    (tmp_path / '3333.json').write_text(json.dumps([[day, 50, 50] for day in days[80:]]))
    with pytest.raises(ValueError):
        report(tmp_path, {})
    out = report(tmp_path, {'2222': days[78], '3333': days[10]})
    assert out['listed'] == 1 and out['delisted'] == 1
    row = out['holding'][30]
    assert row['delisted_only_last_price'] == {**row['delisted_only_last_price'], 'trades': 1}
    assert abs(row['delisted_only_last_price']['mean_net_return']) < .15
    assert row['delisted_only_worthless']['mean_net_return'] < -.99
    assert row['with_delisted_last_price']['trades'] == row['survivors_only']['trades'] + 1
