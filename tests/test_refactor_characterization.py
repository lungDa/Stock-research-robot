"""Pin write order and gate order of the annual cash-dividend and corporate-action
workers, so splitting their long run() functions cannot change side effects."""
from datetime import datetime
from unittest.mock import Mock
import pytest, requests
from app.db import get, put
from app.services.freshness import TAIPEI
from tests.test_cashflow_report import SYMBOLS, CATALOG, report, seed_catalog


@pytest.fixture(autouse=True)
def fixed_cash_year(monkeypatch):
    """Cash-dividend cases expect 2025 as the latest complete year."""
    import jobs.refresh_cash_dividends as job
    monkeypatch.setattr(job, 'local_now', lambda: datetime(2026, 11, 9, 10, tzinfo=TAIPEI))


def record_puts(monkeypatch, module):
    keys = []
    def recording(key, value):
        keys.append(key)
        return put(key, value)
    monkeypatch.setattr(module, 'put', recording)
    return keys


def test_cash_catalog_rejection_cools_source_and_writes_job_last(monkeypatch):
    import jobs.refresh_cash_dividends as job
    response = Mock(status_code=403)
    monkeypatch.setattr(job, 'request', Mock(side_effect=requests.HTTPError(response=response)))
    keys = record_puts(monkeypatch, job)
    result = job.run(['2330'], max_requests=1, years=1)
    assert result['state'] == 'failed' and result['cash_requests'] == 1 and result['failed_feeds'] == 1
    assert keys == ['cashflow:catalog_state', 'annual:source:mopsfin', 'jobs:cash_dividends']
    assert get('cashflow:catalog_state')['next_attempt'] > 0


def test_cash_company_missing_from_report_is_marked_missing_in_order(monkeypatch):
    import jobs.refresh_cash_dividends as job
    seed_catalog()
    monkeypatch.setattr(job, 'request', Mock(return_value=report(SYMBOLS[:2])))
    keys = record_puts(monkeypatch, job)
    result = job.run(SYMBOLS, max_requests=1, years=1)
    assert result['updated_fields'] == 2 and result['missing_fields'] == 2
    assert result['missing_reasons'] == {'尚無已核對的合併範圍／公司欄位': 2}
    assert keys == ['cashflow:cursor:priority:2025',
                    'cashflow:official:2330.TW', 'cashflow:state:2330.TW:2025',
                    'cashflow:official:2412.TW', 'cashflow:state:2412.TW:2025',
                    'cashflow:state:2886.TW:2025', 'cashflow:state:6488.TWO:2025',
                    'cashflow:year_cursor', 'cashflow:year_cursor', 'jobs:cash_dividends']
    assert get('cashflow:state:6488.TWO:2025')['status'] == 'missing'


def test_cash_unparseable_report_fails_each_company_for_a_day(monkeypatch):
    import jobs.refresh_cash_dividends as job
    seed_catalog()
    monkeypatch.setattr(job, 'request', Mock(return_value='<html>not a report</html>'))
    keys = record_puts(monkeypatch, job)
    result = job.run(SYMBOLS, max_requests=1, years=1)
    assert result['failed_feeds'] == 4 and result['state'] == 'partial'
    assert result['failure_details'][0]['affected_symbols'] == 4
    assert keys == ['cashflow:cursor:priority:2025'] + [f'cashflow:state:{s}:2025' for s in sorted(SYMBOLS)] + [
        'cashflow:year_cursor', 'cashflow:year_cursor', 'jobs:cash_dividends']
    state = get('cashflow:state:2330.TW:2025')
    assert state['status'] == 'failed' and state['next_attempt'] - state['last_attempt'] == 86400


def test_cash_timeout_halves_batch_and_stops_without_company_state(monkeypatch):
    import jobs.refresh_cash_dividends as job
    seed_catalog()
    monkeypatch.setattr(job, 'request', Mock(side_effect=requests.ReadTimeout('x')))
    keys = record_puts(monkeypatch, job)
    result = job.run(SYMBOLS, max_requests=2, years=2)
    assert result['cash_requests'] == 1 and result['failed_feeds'] == 4
    assert keys == ['cashflow:cursor:priority:2025', 'cashflow:batch_size', 'cashflow:catalog_state',
                    'cashflow:year_cursor', 'jobs:cash_dividends']
    assert get('cashflow:batch_size')['value'] == 2
    assert get('cashflow:state:2330.TW:2025') is None or get('cashflow:state:2330.TW:2025') == {}


def test_cash_requests_take_the_mopsfin_slot_with_its_cap(monkeypatch):
    import jobs.refresh_cash_dividends as job
    slots = []
    monkeypatch.setattr(job, 'source_slot', lambda source, cap: slots.append((source, cap)) or True)
    monkeypatch.setattr(job, 'request', Mock(side_effect=[CATALOG, report()]))
    result = job.run(SYMBOLS, max_requests=2, years=1)
    assert result['cash_requests'] == 2 and result['updated_fields'] == 4
    assert slots == [('mopsfin', 48), ('mopsfin', 48)]


def test_cash_candidate_backoff_is_read_through_the_run_time_db_binding(monkeypatch):
    import app.db
    import jobs.refresh_cash_dividends as job
    seed_catalog()
    real = app.db.get_many
    reads = []
    def recording(keys):
        reads.append(list(keys))
        return real(keys)
    monkeypatch.setattr(app.db, 'get_many', recording)
    import time
    for s in SYMBOLS:
        put(f'cashflow:state:{s}:2025', {'status': 'failed', 'next_attempt': time.time() + 3600})
    loader = Mock()
    monkeypatch.setattr(job, 'request', loader)
    result = job.run(SYMBOLS, max_requests=1, years=1)
    assert result['cash_requests'] == 0 and loader.call_count == 0
    assert any(k.startswith('quote:') for k in reads[0])
    assert any('cashflow:state:2330.TW:2025' in keys for keys in reads[1:])


def corporate(monkeypatch, slots):
    from jobs import refresh_corporate_actions as worker
    from tests.test_price_integrity import finmind_stub
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    loader = Mock(side_effect=finmind_stub)
    monkeypatch.setattr(worker, 'fetch_json', loader)
    calls = []
    def slot(source, cap):
        calls.append((source, cap))
        return slots.get(source, True)
    monkeypatch.setattr(worker, 'source_slot', slot)
    return worker, loader, calls


# Fixed here on purpose: a change to the corporate share must change this test.
SHARE = ('finmind_corporate', 40)
QUOTA = ('finmind', 300)   # 2026-12-31: shared daily cap 100 -> 300 (finmind_budget)


@pytest.mark.parametrize('denied,reason,expected_calls', [
    ('finmind_corporate', 'corporate_share', [SHARE]),
    ('finmind', 'source_quota', [SHARE, QUOTA]),
])
def test_corporate_gates_reserve_share_before_shared_quota(monkeypatch, denied, reason, expected_calls):
    worker, loader, calls = corporate(monkeypatch, {denied: False})
    result = worker.run(['2330.TW'], max_requests=10)
    assert result['stop_reason'] == reason and result['action_requests'] == 0
    assert calls == expected_calls and loader.call_count == 0
    assert result['pending_feeds'] == 4


def test_corporate_shared_cooldown_is_checked_before_any_quota(monkeypatch):
    import time
    worker, loader, calls = corporate(monkeypatch, {})
    put('annual:source:finmind', {'next_attempt': time.time() + 3600})
    result = worker.run(['2330.TW'], max_requests=10)
    assert result['stop_reason'] == 'source_cooldown' and calls == [] and loader.call_count == 0


def test_corporate_request_limit_is_checked_before_quota(monkeypatch):
    worker, loader, calls = corporate(monkeypatch, {})
    result = worker.run(['2330.TW'], max_requests=1)
    assert result['action_requests'] == 1 and result['stop_reason'] == 'request_limit'
    assert calls == [SHARE, QUOTA] and result['pending_feeds'] == 3


def test_corporate_time_budget_stops_before_quota(monkeypatch):
    worker, loader, calls = corporate(monkeypatch, {})
    result = worker.run(['2330.TW'], max_requests=10, seconds=-1)
    assert result['stop_reason'] == 'time_budget' and calls == [] and result['action_requests'] == 0


def test_corporate_time_budget_is_exceeded_only_strictly_after_the_limit(monkeypatch):
    worker, loader, calls = corporate(monkeypatch, {})
    monkeypatch.setattr(worker.time, 'monotonic', lambda: 1000.0)
    result = worker.run(['2330.TW'], max_requests=1, seconds=0)
    assert result['action_requests'] == 1 and result['stop_reason'] == 'request_limit'
