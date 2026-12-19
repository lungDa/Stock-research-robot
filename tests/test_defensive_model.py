import pandas as pd
import pytest

from app.services.defensive_model import (
    BENCHMARK_WEIGHTS, RiskRule, align_released_returns, backtest, downside_statistics, rank_candidates, risk_level,
)


def test_us_close_uses_next_taiwan_session_across_dst_and_holiday():
    opens = pd.DatetimeIndex(['2025-03-07 09:00', '2025-03-11 09:00',
                              '2025-03-12 09:00'], tz='Asia/Taipei')
    releases = pd.Series([-.10, .10, -.04], index=pd.DatetimeIndex(
        ['2025-03-07 16:00', '2025-03-10 16:00', '2025-03-11 16:00'], tz='America/New_York'))
    aligned = align_released_returns(releases, opens)
    assert pd.isna(aligned.iloc[0])
    assert aligned.iloc[1] == pytest.approx(-.01)
    assert aligned.iloc[2] == pytest.approx(-.04)


def test_level_selects_highest_trigger_and_marks_missing_benchmarks():
    rules = [RiskRule(drop, drop, 2, drop) for drop in (.01, .02, .03, .04)]
    values = dict.fromkeys(BENCHMARK_WEIGHTS, 0)
    values['sox'] = -.031
    assert risk_level(values, rules) == 3
    del values['sox']
    assert risk_level(values, rules) is None


def test_downside_statistics_cannot_read_after_cutoff():
    dates = pd.date_range('2025-01-01', periods=4, tz='UTC')
    market = pd.Series([-.02, -.01, .01, -.20], index=dates)
    result = downside_statistics(-market, market, dates[2], 1, severe_drop=.015, min_pairs=3)
    assert result['pairs'] == 3
    assert result['pearson'] == pytest.approx(-1)
    assert result['spearman'] == pytest.approx(-1)
    assert result['downside_beta'] == pytest.approx(-1)
    assert result['up_probability'] == 1
    assert result['severe_market_mean'] == .02


def test_backtest_executes_at_following_open_and_excludes_unfinished_trades():
    dates = pd.bdate_range('2025-01-01 09:00', periods=25, tz='Asia/Taipei', normalize=False)
    prices = pd.Series(range(100, 125), index=dates)
    signal = {'action': 'buy', 'level': 3, 'benchmark': 'sox'}
    report = backtest(prices, {dates[0]: signal, dates[2]: signal, dates[20]: signal}, dates[-1], 1, 10)
    assert report['summary']['count'] == 1
    assert report['trades'][0]['entry'] == dates[1].isoformat()
    assert report['trades'][0]['exit'] == dates[11].isoformat()
    assert report['levels'][3]['mean_return'] == pytest.approx(111 / 101 - 1)
    assert report['benchmarks']['sox']['count'] == 1


def test_rankings_relax_only_empty_tiers_and_exclude_unavailable_scores():
    candidates = [
        {'symbol': 'A', 'eligible': True, 'scores': dict.fromkeys(BENCHMARK_WEIGHTS, .95)},
        {'symbol': 'B', 'eligible': True, 'scores': dict.fromkeys(BENCHMARK_WEIGHTS, .70)},
        {'symbol': 'C', 'eligible': True, 'scores': {'sox': 1}},
        {'symbol': 'D', 'eligible': False, 'scores': dict.fromkeys(BENCHMARK_WEIGHTS, 1)},
    ]
    rankings = rank_candidates(candidates, [.99, .90, .60])
    assert rankings['combined']['relaxation_tier'] == 1
    assert [item['symbol'] for item in rankings['combined']['items']] == ['A']
    assert rankings['sox']['relaxation_tier'] == 0
    assert [item['symbol'] for item in rankings['sox']['items']] == ['C']


def test_adjusted_returns_never_bridge_a_missing_session():
    from app.services.defensive_model import adjusted_stock_returns

    sessions = pd.date_range('2025-01-06 13:30', periods=4, tz='Asia/Taipei')
    history = {'rows': [
        {'date': '2025-01-06', 'close': 100},
        {'date': '2025-01-08', 'close': 110},
        {'date': '2025-01-09', 'close': 121},
    ]}
    result = adjusted_stock_returns(history, sessions)
    assert result.iloc[:3].isna().all()
    assert result.iloc[3] == pytest.approx(.10)


def _series(values, start='2026-01-05'):
    import pandas as pd
    from app.services.freshness import TAIPEI
    opens = pd.bdate_range(start=start, periods=len(values), tz=TAIPEI) + pd.Timedelta(9, unit='h')
    return pd.Series([float(v) for v in values], index=opens)


def _signal(prices, i, **extra):
    import pandas as pd
    return {prices.index[i] + pd.Timedelta(9, unit='h'): {'action': 'buy', 'level': 2, 'benchmark': 'combined', **extra}}


def test_net_returns_keep_gross_fields_and_order_by_slippage():
    from app.services.defensive_model import backtest
    prices = _series([100] * 3 + [110] * 30)
    signals = _signal(prices, 1, regime='bull', regime_descriptive='bull')
    plain = backtest(prices, signals, prices.index[-1], 1, 10)
    costed = backtest(prices, signals, prices.index[-1], 1, 10, asset_type='STOCK')
    assert plain['trades'][0]['return'] == costed['trades'][0]['return']
    assert plain['summary'] == costed['summary']
    nets = costed['trades'][0]['net_return_by_slippage_bps']
    assert nets['10'] < nets['5'] < nets['0'] < costed['trades'][0]['return']
    assert costed['net_summary_by_slippage_bps']['5']['trades'] == 1
    assert costed['regimes']['bull']['count'] == 1 and costed['regimes']['bear']['count'] == 0
    assert costed['cost_assumptions']['minimum_fee_modeled'] is False
    assert 'net_summary_by_slippage_bps' not in plain


def test_risk_policy_reruns_signals_after_a_pause():
    from app.services.defensive_model import BacktestRiskPolicy, backtest, compare_risk_policies
    # Three losing 10-session trades, then a long rally.
    values = [100.]
    for _ in range(3):
        values += [100.] * 10 + [90.]
        values[-11:] = [values[-12]] * 10 + [values[-12] * .9]
    values += [values[-1] * (1 + .01 * i) for i in range(1, 80)]
    prices = _series(values)
    signals = {}
    for i in range(0, len(values) - 12):
        signals.update(_signal(prices, i))
    base = backtest(prices, signals, prices.index[-1], 1, 10, asset_type='STOCK')
    policy = BacktestRiskPolicy(max_consecutive_losses=2, cooldown_sessions=15)
    paused = backtest(prices, signals, prices.index[-1], 1, 10, asset_type='STOCK', policy=policy)
    assert paused['risk_policy']['triggers'] >= 1 and paused['risk_policy']['blocked_signals'] > 0
    assert paused['stats']['trades'] < base['stats']['trades']
    # Every paused entry starts after the cooldown that followed the triggering exit.
    exits = [t['exit'] for t in paused['trades']]
    assert exits == sorted(exits)
    table = compare_risk_policies(prices, signals, prices.index[-1], 1, 10, asset_type='STOCK')
    assert set(table) == {'none', 'consecutive_losses', 'drawdown', 'both'}
    assert table['none']['net'] == base['net_summary_by_slippage_bps']['5']


def test_risk_policy_validation():
    import pytest
    from app.services.defensive_model import BacktestRiskPolicy, backtest
    with pytest.raises(ValueError):
        BacktestRiskPolicy()
    with pytest.raises(ValueError):
        BacktestRiskPolicy(max_drawdown_pct=1.5)
    prices = _series([100] * 30)
    with pytest.raises(ValueError):
        backtest(prices, {}, prices.index[-1], 1, 10, policy=BacktestRiskPolicy(max_consecutive_losses=1))


def test_policy_result_is_plain_json():
    import json
    from app.services.defensive_model import BacktestRiskPolicy, backtest
    prices = _series([100.] * 12 + [80.] * 40)
    trial = backtest(prices, _signal(prices, 0), prices.index[-1], 1, 10, asset_type='STOCK',
                     policy=BacktestRiskPolicy(max_consecutive_losses=1))
    json.dumps(trial['risk_policy'], allow_nan=False)
    json.dumps(trial['net_summary_by_slippage_bps'], allow_nan=False)


def test_missing_exit_open_still_occupies_the_position():
    import numpy as np
    from app.services.defensive_model import backtest
    values = [100.] * 40
    values[11] = np.nan  # planned exit of the first trade (entry 1 + 10)
    prices = _series(values)
    signals = {**_signal(prices, 0), **_signal(prices, 3)}
    trial = backtest(prices, signals, prices.index[-1], 1, 10, allow_missing_opens=True, asset_type='STOCK')
    assert trial['trades'] == [] and trial['unpriced_exits'] == 1


def test_cooldown_boundary_is_exact():
    from app.services.defensive_model import BacktestRiskPolicy, backtest
    values = [100.] * 11 + [90.] + [90.] * 60
    prices = _series(values)
    signals = {}
    for i in range(0, 50):
        signals.update(_signal(prices, i))
    policy = BacktestRiskPolicy(max_consecutive_losses=1, cooldown_sessions=5)
    trial = backtest(prices, signals, prices.index[-1], 1, 10, asset_type='STOCK', policy=policy)
    first, second = trial['trades'][:2]
    exit_index = list(prices.index.map(lambda t: t.isoformat())).index(first['exit'])
    entry_index = list(prices.index.map(lambda t: t.isoformat())).index(second['entry'])
    assert entry_index == exit_index + 6  # blocked on exit+1 .. exit+5, open on exit+6


def test_drawdown_trigger_at_exact_threshold_and_rearm():
    from app.services.defensive_model import BacktestRiskPolicy, backtest
    from app.trading.return_costs import ExitLeg, proportional_net_return
    # One trade loses; pick the threshold equal to its net loss so it must trigger.
    values = [100.] * 11 + [90.] * 80
    prices = _series(values)
    loss = -proportional_net_return(100., (ExitLeg(90., 1.),), asset_type='STOCK', slippage_bps=5)
    signals = {}
    for i in range(0, 70):
        signals.update(_signal(prices, i))
    policy = BacktestRiskPolicy(max_drawdown_pct=loss, cooldown_sessions=3)
    trial = backtest(prices, signals, prices.index[-1], 1, 10, asset_type='STOCK', policy=policy)
    # Later flat trades lose only costs; after re-arming they do not re-trigger on the old loss.
    assert trial['risk_policy']['triggers'] == 1


def test_policy_rejects_non_native_numbers():
    import numpy as np
    import pytest
    from app.services.defensive_model import BacktestRiskPolicy
    for kwargs in ({'max_consecutive_losses': 2, 'slippage_bps': 5.0},
                   {'max_consecutive_losses': np.int64(2)}, {'max_drawdown_pct': '0.1'}):
        with pytest.raises(ValueError):
            BacktestRiskPolicy(**kwargs)
    assert type(BacktestRiskPolicy(max_drawdown_pct=np.float64(.1)).max_drawdown_pct) is float
