from jobs.v26_market_coverage import inspect

def test_missing_never_counts_as_zero():
    years = [2025, 2024]
    docs = {'financial:official:2412.TW': {'rows': {'2025': {'eps': 3.1, 'roe_pct': 12.0}}},
            'cashflow:official:2412.TW': {'rows': {'2025': {'cash_dividends_paid': 0}}}}
    result = inspect('2412.TW', docs, years)
    assert result['known'] == 3
    assert result['expected'] == 6
    assert result['coverage'] == 0.5
    assert '2024:eps' in result['missing']

def test_nonfinite_is_missing():
    result = inspect('2412.TW', {'annual:shared:2412.TW': {'rows': {'2025': {'eps': float('nan')}}}}, [2025])
    assert result['known'] == 0


def test_batch_size_all_and_bounds():
    from jobs.v26_market_coverage import batch_size
    assert batch_size('all', 1993) == 1993
    assert batch_size('80', 1993) == 80
    assert batch_size('5', 1993) == 20
    assert batch_size('9999', 100) == 100
    assert batch_size('junk', 100) == 80


def test_daily_history_records_only_whole_market_passes():
    from jobs.v26_market_coverage import daily_history
    partial = {'market_complete': False, 'universe_verified': True}
    full = {'market_complete': True, 'universe_verified': True, 'coverage_ratio_market': 0.12,
            'markets': {'TW': {'universe_symbols': 1000, 'known_items': 5, 'expected_items_audited': 50,
                               'coverage_ratio_audited': 0.1, 'missing_by_factor_audited': {}}}}
    history = daily_history({}, partial, '2026-12-09')
    assert history['days'] == []
    history = daily_history(history, full, '2026-12-09')
    history = daily_history(history, {**full, 'coverage_ratio_market': 0.2}, '2026-12-09')
    assert [d['coverage_ratio_market'] for d in history['days']] == [0.2]
    assert 'missing_by_factor_audited' not in history['days'][0]['markets']['TW']
    history = daily_history(history, full, '2026-12-10', keep=1)
    assert [d['date'] for d in history['days']] == ['2026-12-10']


def test_rotating_sample_never_overwrites_todays_whole_market_point():
    from jobs.v26_market_coverage import daily_history
    full = {'market_complete': True, 'universe_verified': True, 'coverage_ratio_market': 0.12, 'markets': {}}
    history = daily_history({}, full, '2026-12-09')
    later = daily_history(history, {**full, 'coverage_ratio_market': 0.5}, '2026-12-09', full_pass=False)
    assert [d['coverage_ratio_market'] for d in later['days']] == [0.12]
    gone = daily_history(history, {'market_complete': False}, '2026-12-09')
    assert len(gone['days']) == 1
