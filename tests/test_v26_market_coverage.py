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


def _seed_universe(count):
    import time
    from app.db import put
    from app.services.market_coverage import REGISTRY_SOURCES
    now = time.time()
    codes = [str(1000 + i) for i in range(count - 1)]
    put('official:catalog:TW', {'at': now, 'source': REGISTRY_SOURCES['TW'], 'scope': 'OFFICIAL_COMPANY_REGISTRY',
                                'data': {c: {'kind': 'STOCK', 'name': c} for c in codes}})
    put('official:catalog:TWO', {'at': now, 'source': REGISTRY_SOURCES['TWO'], 'scope': 'OFFICIAL_COMPANY_REGISTRY',
                                 'data': {'6488': {'kind': 'STOCK', 'name': '6488'}}})
    common = {'at': now, 'verified': True, 'method': 'OFFICIAL_COMPANY_REGISTRY'}
    symbols = sorted([c + '.TW' for c in codes] + ['6488.TWO'])
    put('v26:universe:verified_symbols', {**common, 'symbols': symbols})
    put('v26:universe:audit', common)
    put('v26:coverage:cursor', {'value': 0})
    return symbols


class Clock:
    """Fake monotonic clock; each database read costs `cost` seconds."""
    def __init__(self, cost=0):
        self.now = 0.0
        self.cost = cost

    def monotonic(self):
        return self.now


def _query_canceled():
    import psycopg.errors
    from sqlalchemy.exc import OperationalError
    return OperationalError('SELECT', {}, psycopg.errors.QueryCanceled('canceling statement due to statement timeout'))


def _install(monkeypatch, cov, clock, fail_on=None, error=None):
    import time, types
    monkeypatch.setattr(cov, 'time', types.SimpleNamespace(time=time.time, monotonic=clock.monotonic))
    real = cov.get_many
    calls = []
    def reading(keys, timeout_seconds=None):
        if any(k.startswith('quote:') for k in keys):
            calls.append({'keys': list(keys), 'timeout': timeout_seconds})
            if fail_on is not None and len(calls) == fail_on:
                raise (error or _query_canceled())
            clock.now += clock.cost
        return real(keys, timeout_seconds=timeout_seconds)
    monkeypatch.setattr(cov, 'get_many', reading)
    return calls


def test_whole_market_pass_reads_sixteen_symbols_per_round_trip(monkeypatch):
    import jobs.v26_market_coverage as cov
    symbols = _seed_universe(40)
    monkeypatch.setenv('COVERAGE_BATCH_LIMIT', 'all')
    calls = _install(monkeypatch, cov, Clock())
    result = cov.run()
    assert result['universe_symbols'] == len(symbols) == 40
    assert [len(c['keys']) for c in calls] == [80, 80, 40]
    assert all(0 < c['timeout'] <= cov.READ_SECONDS for c in calls)
    assert result['batch_complete'] is True and result['stopped_early'] is False
    assert result['audited_symbols'] == 40


def test_documents_pair_with_their_symbol_across_the_sixteen_boundary(monkeypatch):
    import jobs.v26_market_coverage as cov
    from app.db import put
    from app.services.freshness import local_now
    from jobs.v26_six_factor_coverage import field_ends
    symbols = _seed_universe(40)
    year = str(field_ends(local_now().date())['eps'])
    put('financial:official:' + symbols[15], {'rows': {year: {'eps': 2.5}}})
    put('cashflow:official:' + symbols[16], {'rows': {year: {'cash_dividends_paid': 1.0}}})
    monkeypatch.setenv('COVERAGE_BATCH_LIMIT', 'all')
    _install(monkeypatch, cov, Clock())
    result = cov.run()
    assert result['known_fields'] == 2


def test_time_budget_saves_partial_progress_instead_of_being_killed(monkeypatch):
    import jobs.v26_market_coverage as cov
    from app.db import get
    _seed_universe(40)
    monkeypatch.setenv('COVERAGE_BATCH_LIMIT', 'all')
    monkeypatch.setenv('COVERAGE_SECONDS', '140')
    calls = _install(monkeypatch, cov, Clock(cost=100))
    result = cov.run()
    # Reads start at 0 s and 100 s; the third would begin past the deadline.
    assert len(calls) == 2 and calls[1]['timeout'] == cov.READ_SECONDS
    assert result['stopped_early'] is True and result['batch_complete'] is False
    assert result['audited_symbols'] == 32 and result['market_symbols'] == 32
    assert get('v26:coverage:cursor')['value'] == 32
    six = get('v27:coverage:six_factor_provisional')
    assert six['audited_symbols'] == 32 and six['universe_symbols'] == 40 and six['market_complete'] is False


def test_cancelled_query_keeps_batches_already_read(monkeypatch):
    import jobs.v26_market_coverage as cov
    from app.db import get
    _seed_universe(40)
    monkeypatch.setenv('COVERAGE_BATCH_LIMIT', 'all')
    _install(monkeypatch, cov, Clock(), fail_on=2)
    result = cov.run()
    assert result['stopped_early'] is True and result['audited_symbols'] == 16
    assert result['stop_reason'] == 'query_timeout'
    assert get('v26:coverage:cursor')['value'] == 16


def test_other_read_failures_propagate_and_keep_the_previous_snapshot(monkeypatch):
    import pytest
    import jobs.v26_market_coverage as cov
    from app.db import get, put
    _seed_universe(40)
    put('v26:coverage:diagnostic', {'state': 'diagnostic', 'marker': 'previous'})
    monkeypatch.setenv('COVERAGE_BATCH_LIMIT', 'all')
    _install(monkeypatch, cov, Clock(), fail_on=1, error=ValueError('bad JSON'))
    with pytest.raises(ValueError):
        cov.run()
    assert get('v26:coverage:diagnostic')['marker'] == 'previous'
    assert get('v26:coverage:cursor')['value'] == 0


def test_read_limit_shrinks_to_the_remaining_budget(monkeypatch):
    import jobs.v26_market_coverage as cov
    _seed_universe(40)
    monkeypatch.setenv('COVERAGE_BATCH_LIMIT', 'all')
    monkeypatch.setenv('COVERAGE_SECONDS', '30')
    calls = _install(monkeypatch, cov, Clock(cost=15))
    result = cov.run()
    assert [c['timeout'] for c in calls] == [20.0, 15.0]
    assert result['stop_reason'] == 'time_budget' and result['audited_symbols'] == 32


def test_publish_reads_and_write_are_bounded(monkeypatch):
    import jobs.v26_market_coverage as cov
    _seed_universe(40)
    monkeypatch.setenv('COVERAGE_BATCH_LIMIT', 'all')
    _install(monkeypatch, cov, Clock())
    reads, writes = [], []
    real_get, real_put = cov.get_many, cov.put_many
    def get_many(keys, timeout_seconds=None):
        reads.append((tuple(keys), timeout_seconds))
        return real_get(keys, timeout_seconds=timeout_seconds)
    def put_many(documents, timeout_seconds=None):
        writes.append(timeout_seconds)
        return real_put(documents, timeout_seconds=timeout_seconds)
    monkeypatch.setattr(cov, 'get_many', get_many)
    monkeypatch.setattr(cov, 'put_many', put_many)
    cov.run()
    publish = [r for r in reads if r[0] in (('jobs:cash_dividends',), ('v27:coverage:daily_history',))]
    assert len(publish) == 2 and all(t is not None and t <= cov.READ_SECONDS for _, t in publish)
    assert len(writes) == 1 and 0 < writes[0] <= cov.WRITE_SECONDS


def test_history_read_timeout_leaves_the_stored_series_alone(monkeypatch):
    import jobs.v26_market_coverage as cov
    from app.db import get, put
    _seed_universe(40)
    put('v27:coverage:daily_history', {'days': [{'date': '2026-12-01', 'coverage_ratio_market': 0.5}]})
    monkeypatch.setenv('COVERAGE_BATCH_LIMIT', 'all')
    _install(monkeypatch, cov, Clock())
    real_get = cov.get_many
    def get_many(keys, timeout_seconds=None):
        if keys == ['v27:coverage:daily_history']:
            raise _query_canceled()
        return real_get(keys, timeout_seconds=timeout_seconds)
    monkeypatch.setattr(cov, 'get_many', get_many)
    result = cov.run()
    assert result['batch_complete'] is True
    assert get('v27:coverage:daily_history')['days'][0]['coverage_ratio_market'] == 0.5


def test_zero_denominator_is_null_through_api_and_card(monkeypatch):
    import jobs.v26_market_coverage as cov
    from app.db import put
    from app.api.v26_coverage import summary
    from app.ui.v26_coverage_dashboard import ratio_label
    symbols = _seed_universe(40)
    for symbol in symbols:
        put('quote:' + symbol, {'kind': 'ETF'})
    monkeypatch.setenv('COVERAGE_BATCH_LIMIT', 'all')
    _install(monkeypatch, cov, Clock())
    result = cov.run()
    assert result['audited_symbols'] == 40 and result['partial_coverage_ratio'] is None
    body = summary(user='u')
    assert body['three_field_diagnostic']['coverage_ratio'] is None
    assert body['six_factor_provisional']['coverage_ratio'] is None
    assert ratio_label(body['three_field_diagnostic']) == '無可計算資料'
    assert ratio_label(body['six_factor_provisional']) == '無可計算資料'


def test_budget_spent_before_first_read_records_nothing_audited(monkeypatch):
    import jobs.v26_market_coverage as cov
    from app.db import get, put
    _seed_universe(40)
    put('v26:coverage:cursor', {'value': 5})
    monkeypatch.setenv('COVERAGE_BATCH_LIMIT', 'all')
    clock = Clock()
    calls = _install(monkeypatch, cov, clock)
    real_budget = cov.seconds_budget
    def spent(value, default=140.0):
        clock.now += 1000  # init_db and universe reads used the whole budget
        return real_budget(value, default)
    monkeypatch.setattr(cov, 'seconds_budget', spent)
    result = cov.run()
    assert calls == [] and result['audited_symbols'] == 0 and result['stopped_early'] is True
    assert get('v26:coverage:cursor')['value'] == 5


def test_next_run_resumes_from_cursor_and_wraps(monkeypatch):
    import jobs.v26_market_coverage as cov
    from app.db import get, put
    symbols = _seed_universe(40)
    put('v26:coverage:cursor', {'value': 32})
    monkeypatch.setenv('COVERAGE_BATCH_LIMIT', 'all')
    calls = _install(monkeypatch, cov, Clock())
    cov.run()
    assert calls[0]['keys'][0] == 'financial:official:' + symbols[32]
    assert calls[0]['keys'][5 * 8] == 'financial:official:' + symbols[0]
    assert get('v26:coverage:cursor')['value'] == 32


def test_early_stop_never_replaces_todays_whole_market_point(monkeypatch):
    import time
    import jobs.v26_market_coverage as cov
    from app.db import get, put
    from app.services.freshness import local_now
    symbols = _seed_universe(40)
    now = time.time()
    from jobs.v26_six_factor_coverage import field_ends
    put('v27:coverage:rolling_observations', {
        'year': local_now().year, 'window': field_ends(local_now().date()), 'universe_verified': True,
        'entries': {s: {'six_known': 1, 'six_expected': 2, 'missing_by_factor': {}, 'at': now,
                        'waiting_since': now} for s in symbols}})
    today = str(local_now().date())
    put('v27:coverage:daily_history', {'days': [{'date': today, 'coverage_ratio_market': 0.99, 'markets': {}}]})
    monkeypatch.setenv('COVERAGE_BATCH_LIMIT', 'all')
    monkeypatch.setenv('COVERAGE_SECONDS', '140')
    _install(monkeypatch, cov, Clock(cost=100))
    result = cov.run()
    assert result['stopped_early'] is True
    assert result['rolling']['market_complete'] is True  # without full_pass this would overwrite
    assert [d['coverage_ratio_market'] for d in get('v27:coverage:daily_history')['days']] == [0.99]


def test_publish_budget_spent_fails_before_writing(monkeypatch):
    import pytest
    import jobs.v26_market_coverage as cov
    from app.db import get, put
    _seed_universe(40)
    put('v26:coverage:diagnostic', {'state': 'diagnostic', 'marker': 'previous'})
    monkeypatch.setenv('COVERAGE_BATCH_LIMIT', 'all')
    clock = Clock()
    _install(monkeypatch, cov, clock)
    real_get = cov.get_many
    writes = []
    def get_many(keys, timeout_seconds=None):
        if keys == ['v27:coverage:daily_history']:
            clock.now += cov.PUBLISH_SECONDS  # the history read used the whole window
        return real_get(keys, timeout_seconds=timeout_seconds)
    monkeypatch.setattr(cov, 'get_many', get_many)
    monkeypatch.setattr(cov, 'put_many', lambda *a, **k: writes.append(1))
    with pytest.raises(cov.BudgetSpent, match='publish_budget'):
        cov.run()
    assert writes == []
    assert get('v26:coverage:diagnostic')['marker'] == 'previous'


def test_cancelled_write_keeps_cursor_and_previous_snapshot(monkeypatch):
    import pytest
    import jobs.v26_market_coverage as cov
    from app.db import get, put
    _seed_universe(40)
    put('v26:coverage:cursor', {'value': 7})
    put('v26:coverage:diagnostic', {'state': 'diagnostic', 'marker': 'previous'})
    monkeypatch.setenv('COVERAGE_BATCH_LIMIT', 'all')
    _install(monkeypatch, cov, Clock())
    def cancelled(documents, timeout_seconds=None):
        raise _query_canceled()
    monkeypatch.setattr(cov, 'put_many', cancelled)
    with pytest.raises(Exception):
        cov.run()
    assert get('v26:coverage:cursor')['value'] == 7
    assert get('v26:coverage:diagnostic')['marker'] == 'previous'


def test_put_many_stops_before_a_statement_once_its_deadline_passed(monkeypatch):
    import pytest
    import app.db as db
    db.put('deadline:key', {'v': 1})
    times = iter([0.0, 10.0])  # deadline set at 0 s with 5 s; first statement checks at 10 s
    monkeypatch.setattr('time.monotonic', lambda: next(times))
    with pytest.raises(db.DeadlineExceeded):
        db.put_many({'deadline:key': {'v': 2}}, timeout_seconds=5)
    monkeypatch.undo()
    assert db.get('deadline:key') == {'v': 1}
    assert db.is_query_timeout(db.DeadlineExceeded())


def _count_sql(engine):
    from sqlalchemy import event
    seen = []
    def listener(conn, cursor, statement, params, context, many):
        seen.append(statement.split()[0].upper())
    event.listen(engine, 'before_cursor_execute', listener)
    return seen, lambda: event.remove(engine, 'before_cursor_execute', listener)


def test_slow_checkout_past_the_deadline_sends_no_sql(monkeypatch):
    import pytest
    import app.db as db
    from sqlalchemy.orm import Session as OrmSession
    db.put('checkout:key', {'v': 1})
    clock = {'now': 0.0}
    monkeypatch.setattr('time.monotonic', lambda: clock['now'])
    real_connection = OrmSession.connection
    def slow_connection(self, *args, **kwargs):
        clock['now'] += 10  # pool wait + pre-ping took 10 s
        return real_connection(self, *args, **kwargs)
    monkeypatch.setattr(OrmSession, 'connection', slow_connection)
    seen, stop = _count_sql(db.engine)
    try:
        with pytest.raises(db.DeadlineExceeded):
            db.put_many({'checkout:key': {'v': 2}}, timeout_seconds=5)
        with pytest.raises(db.DeadlineExceeded):
            db.get_many(['checkout:key'], timeout_seconds=5)
    finally:
        stop()
    assert [s for s in seen if s in ('INSERT', 'SELECT', 'UPDATE')] == []
    monkeypatch.undo()
    assert db.get('checkout:key') == {'v': 1}


def test_deadline_after_upsert_before_commit_rolls_back(monkeypatch):
    import pytest
    import app.db as db
    db.put('commit:key', {'v': 1})
    times = iter([0.0, 1.0, 10.0])  # deadline at 0 s (+5); upsert check at 1 s; COMMIT check at 10 s
    monkeypatch.setattr('time.monotonic', lambda: next(times))
    seen, stop = _count_sql(db.engine)
    try:
        with pytest.raises(db.DeadlineExceeded):
            db.put_many({'commit:key': {'v': 2}}, timeout_seconds=5)
    finally:
        stop()
    monkeypatch.undo()
    assert 'INSERT' in seen  # the upsert really ran
    assert db.get('commit:key') == {'v': 1}


def test_old_snapshot_with_zero_denominator_reads_as_null():
    import time
    from app.db import put
    from app.api.v26_coverage import summary
    from app.ui.v26_coverage_dashboard import ratio_label
    now = time.time()
    put('v26:coverage:diagnostic', {'at': now, 'market_symbols': 0, 'known_fields': 0,
                                    'expected_fields': 0, 'partial_coverage_ratio': 0})
    put('v27:coverage:six_factor_provisional', {'at': now, 'stock_count': 0, 'known_items': 0,
                                                'expected_items': 0, 'coverage_ratio': 0})
    body = summary(user='u')
    assert body['three_field_diagnostic']['coverage_ratio'] is None
    assert body['six_factor_provisional']['coverage_ratio'] is None
    assert ratio_label(body['six_factor_provisional']) == '無可計算資料'
    put('v26:coverage:diagnostic', {'at': now, 'market_symbols': 5, 'known_fields': 0,
                                    'expected_fields': 75, 'partial_coverage_ratio': 0})
    assert summary(user='u')['three_field_diagnostic']['coverage_ratio'] == 0


def test_dashboard_scope_never_calls_a_sample_the_population():
    from app.ui.v26_coverage_dashboard import audit_scope
    assert audit_scope({'audited_symbols': 0, 'universe_symbols': 2000}) == '未稽核（母體 2000 檔）'
    text = audit_scope({'audited_symbols': 16, 'universe_symbols': 2000, 'stopped_early': True})
    assert '16 / 母體 2000' in text and '提前停止' in text
    assert audit_scope({'audited_symbols': 2000, 'universe_symbols': 2000}) == '本次稽核 2000 / 母體 2000 檔'
    assert audit_scope({'stock_count': 80}) == '稽核 80 檔'
    assert '資料庫查詢逾時' in audit_scope({'audited_symbols': 16, 'universe_symbols': 20,
                                          'stopped_early': True, 'stop_reason': 'query_timeout'})
    assert audit_scope({'audited_symbols': 0, 'universe_symbols': 20, 'stopped_early': True,
                        'stop_reason': 'query_timeout'}) == '未稽核（母體 20 檔；資料庫查詢逾時，下次接續）'


def test_seconds_budget_rejects_bad_values():
    from jobs.v26_market_coverage import seconds_budget
    assert seconds_budget('90') == 90
    assert seconds_budget(None) == 140
    assert seconds_budget('nan') == 140
    assert seconds_budget('-5') == 140
