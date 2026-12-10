"""Pin write order and gate order of the annual cash-dividend and corporate-action
workers, so splitting their long run() functions cannot change side effects."""
from unittest.mock import Mock
import pytest, requests
from app.db import get, put
from tests.test_cashflow_report import SYMBOLS, report, seed_catalog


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


def corporate(monkeypatch, slots):
    from jobs import refresh_corporate_actions as worker
    from tests.test_price_integrity import finmind_stub
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    loader = Mock(side_effect=finmind_stub)
    monkeypatch.setattr(worker, 'fetch_json', loader)
    calls = []
    def slot(source, cap):
        calls.append(source)
        return slots.get(source, True)
    monkeypatch.setattr(worker, 'source_slot', slot)
    return worker, loader, calls


@pytest.mark.parametrize('denied,reason,expected_calls', [
    ('finmind_corporate', 'corporate_share', ['finmind_corporate']),
    ('finmind', 'source_quota', ['finmind_corporate', 'finmind']),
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
    assert calls == ['finmind_corporate', 'finmind'] and result['pending_feeds'] == 3


def test_corporate_time_budget_stops_before_quota(monkeypatch):
    worker, loader, calls = corporate(monkeypatch, {})
    result = worker.run(['2330.TW'], max_requests=10, seconds=-1)
    assert result['stop_reason'] == 'time_budget' and calls == [] and result['action_requests'] == 0
