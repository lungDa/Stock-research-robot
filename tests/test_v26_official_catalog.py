import threading

import pytest
import requests

from app.providers.bounded_http import NoRecordsError, ResourceLimitError
from jobs import v26_official_catalog as catalog
from jobs import v26_universe_audit as audit_job

NOW = 1800000000
NO_SLEEP = lambda seconds: None
ROWS = [{'公司代號': '6488', '公司名稱': '環球晶'}]


def ok(*args, **kwargs):
    return {'records': list(ROWS), 'complete': True}


def cached(market='TWO', age=3600, **extra):
    record = {'at': NOW - age, 'source': catalog.ENDPOINTS[market],
              'scope': 'OFFICIAL_COMPANY_REGISTRY',
              'data': {'6488' if market == 'TWO' else '2330': {'kind': 'STOCK', 'name': '公司'}}}
    record.update(extra)
    return record


@pytest.fixture
def store(monkeypatch):
    data = {}
    monkeypatch.setattr(catalog, 'get', lambda key, default=None: data.get(key, default))
    monkeypatch.setattr(catalog, 'put', lambda key, value: data.__setitem__(key, value))
    return data


def _resp(status):
    response = requests.Response()
    response.status_code = status
    return response


def http_error(status):
    return requests.HTTPError(response=_resp(status))


def counting(error):
    calls = []

    def fetch(*args, **kwargs):
        calls.append(kwargs)
        raise error
    return fetch, calls


def test_parse_official_company_registry():
    rows = [{'公司代號': '2330', '公司名稱': '台積電'},
            {'公司代號': '0050', '公司名稱': '基金'}, {'公司代號': '6488', '公司名稱': '環球晶'}]
    result = catalog.parse_companies(rows)
    assert result['2330']['kind'] == 'STOCK'
    assert '0050' in result  # Never infer ETF status from a code prefix.
    assert len(result) == 3


def test_reject_unknown_schema_and_empty():
    with pytest.raises(ValueError):
        catalog.parse_companies([{'stock_id': '2330'}])
    with pytest.raises(ValueError):
        catalog.parse_companies([])


def test_failure_without_cache_raises_and_logs(store):
    fetch, calls = counting(TimeoutError('offline'))
    with pytest.raises(TimeoutError):
        catalog.refresh('TW', now=NOW, fetcher=fetch, sleep=NO_SLEEP, clock=lambda: NOW)
    assert set(store) == {'v26:catalog:error:TW'}
    assert len(calls) == catalog.ATTEMPTS


def test_success_persists_provenance(store):
    catalog.refresh('TWO', now=NOW, fetcher=ok, sleep=NO_SLEEP, clock=lambda: NOW + 5)
    record = store['official:catalog:TWO']
    assert record['source'] == catalog.ENDPOINTS['TWO']
    assert record['scope'] == 'OFFICIAL_COMPANY_REGISTRY'
    assert record['complete'] is False
    assert record['at'] == NOW + 5  # time the download finished


def test_truncated_registry_rejected(store):
    with pytest.raises(ValueError, match='不完整'):
        catalog.refresh('TW', now=NOW, sleep=NO_SLEEP, clock=lambda: NOW,
                        fetcher=lambda *a, **k: {'records': [{'公司代號': '2330'}], 'complete': False})
    assert 'official:catalog:TW' not in store


def test_timeout_retries_with_backoff_then_succeeds(store):
    calls, sleeps = [], []

    def flaky(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) < 3:
            raise requests.ReadTimeout('slow')
        return ok()
    result = catalog.refresh('TWO', now=NOW, fetcher=flaky, sleep=sleeps.append, clock=lambda: NOW)
    assert result['status'] == 'updated'
    assert calls[0]['socket_timeout'] == catalog.SOCKET_TIMEOUTS['TWO']
    assert calls[0]['seconds'] == catalog.ATTEMPT_SECONDS
    assert sleeps == list(catalog.BACKOFF_SECONDS)


@pytest.mark.parametrize('error,attempts', [
    (http_error(429), 3), (http_error(500), 3), (http_error(503), 3),
    (http_error(400), 1), (http_error(403), 1), (http_error(404), 1),
    (requests.HTTPError('no response'), 1),
    (requests.exceptions.ChunkedEncodingError('cut'), 3),
    (requests.ConnectTimeout('down'), 3),
    (NoRecordsError('none', '時間預算'), 3),
    (NoRecordsError('none', '連線中斷'), 3),
    (NoRecordsError('none', ''), 1),            # complete empty array
    (NoRecordsError('none', '大小預算'), 1),
    (ResourceLimitError('官方端點未直接回傳資料'), 1),  # redirect / non-200
])
def test_retry_classification(store, error, attempts):
    fetch, calls = counting(error)
    with pytest.raises(type(error)):
        catalog.refresh('TWO', now=NOW, fetcher=fetch, sleep=NO_SLEEP, clock=lambda: NOW)
    assert len(calls) == attempts


def test_contract_error_is_not_retried(store):
    calls = []

    def bad(*args, **kwargs):
        calls.append(1)
        return {'records': [{'stock_id': '2330'}], 'complete': True}
    with pytest.raises(ValueError):
        catalog.refresh('TW', now=NOW, fetcher=bad, sleep=NO_SLEEP, clock=lambda: NOW)
    assert calls == [1]


class Clock:
    """Fake monotonic clock; each read returns the current time."""
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


def test_attempt_budget_shrinks_to_remaining_time():
    clock = Clock()
    seen = []

    def fetch(*args, **kwargs):
        seen.append((kwargs['seconds'], kwargs['socket_timeout']))
        return ok()
    clock.t = 0
    deadline_clock = Clock()

    def advancing():
        return deadline_clock.t
    # Start at t=0 with budget 75, then jump to t=70 before the attempt.
    calls = iter([0, 70])
    t = {'v': 0}

    def stepping():
        try:
            t['v'] = next(calls)
        except StopIteration:
            pass
        return t['v']
    catalog._download('TWO', fetch, NO_SLEEP, clock=stepping, budget=75)
    assert seen == [(5, (5, 5))]


def test_no_retry_when_backoff_would_pass_deadline():
    clock = Clock()

    def fetch(*args, **kwargs):
        clock.t = 73
        raise requests.ConnectTimeout('down')
    with pytest.raises(requests.ConnectTimeout):
        catalog._download('TWO', fetch, NO_SLEEP, clock=clock, budget=75)
    assert clock.t == 73


def test_hung_download_is_abandoned_at_hard_limit(monkeypatch):
    release = threading.Event()

    def hang(*args, **kwargs):
        release.wait(5)
        return ok()
    monkeypatch.setattr(catalog, 'ATTEMPTS', 1)
    try:
        with pytest.raises(catalog.DownloadTimeout):
            catalog._download('TWO', hang, NO_SLEEP, budget=1.2)
    finally:
        release.set()


def test_stale_cache_used_when_download_fails(store, capsys):
    store['official:catalog:TWO'] = cached(age=2 * 86400)
    before = dict(store['official:catalog:TWO'])
    fetch, _ = counting(requests.ReadTimeout('slow'))
    result = catalog.refresh('TWO', now=NOW, fetcher=fetch, sleep=NO_SLEEP, clock=lambda: NOW)
    assert result['status'] == 'stale_cache' and result['error'] == 'ReadTimeout'
    assert result['age_hours'] == 48.0
    assert store['official:catalog:TWO'] == before  # timestamp not refreshed


def test_cache_expiring_during_retries_is_not_used(store):
    store['official:catalog:TWO'] = cached(age=catalog.REGISTRY_MAX_AGE - 1)
    wall = Clock(NOW)

    def fetch(*args, **kwargs):
        wall.t = NOW + 10
        raise requests.ReadTimeout('slow')
    with pytest.raises(requests.ReadTimeout):
        catalog.refresh('TWO', fetcher=fetch, sleep=NO_SLEEP, clock=wall)


def test_cache_expiring_while_error_is_written_is_not_used(store, monkeypatch):
    store['official:catalog:TWO'] = cached(age=catalog.REGISTRY_MAX_AGE - 1)
    wall = Clock(NOW)

    def slow_put(key, value):
        wall.t = NOW + 2
        store[key] = value
    monkeypatch.setattr(catalog, 'put', slow_put)
    fetch, _ = counting(requests.exceptions.HTTPError(response=_resp(404)))
    with pytest.raises(requests.HTTPError):
        catalog.refresh('TWO', fetcher=fetch, sleep=NO_SLEEP, clock=wall)


@pytest.mark.parametrize('age,usable', [
    (catalog.REGISTRY_MAX_AGE, True), (catalog.REGISTRY_MAX_AGE + 1, False), (-60, False)])
def test_cache_age_edges(age, usable):
    assert (catalog.usable_cache('TWO', NOW, cached(age=age)) is not None) is usable


@pytest.mark.parametrize('bad', [
    {'scope': 'OTHER'}, {'source': 'https://example.invalid'}, {'data': {}},
    {'data': {'64888': {'kind': 'STOCK', 'name': 'x'}}},
    {'data': {'6488': {'kind': 'STOCK', 'name': ' '}}},
    {'data': {'6488': {'kind': 'ETF', 'name': 'x'}}},
])
def test_invalid_fresh_cache_is_downloaded_again(store, bad):
    store['official:catalog:TWO'] = cached(age=60, **bad)
    result = catalog.refresh('TWO', now=NOW, fetcher=ok, sleep=NO_SLEEP, clock=lambda: NOW)
    assert result['status'] == 'updated'
    assert catalog.usable_cache('TWO', NOW, cached(age=60, **bad)) is None


def test_valid_fresh_cache_skips_download(store):
    store['official:catalog:TWO'] = cached(age=60)
    fetch, calls = counting(AssertionError('must not download'))
    assert catalog.refresh('TWO', now=NOW, fetcher=fetch, clock=lambda: NOW)['status'] == 'cached'
    assert calls == []


def test_download_failing_audit_rules_keeps_old_cache(store):
    store['official:catalog:TWO'] = cached(age=2 * 86400)
    before = dict(store['official:catalog:TWO'])
    nameless = lambda *a, **k: {'records': [{'CompanyCode': '6488'}], 'complete': True}
    result = catalog.refresh('TWO', now=NOW, fetcher=nameless, sleep=NO_SLEEP, clock=lambda: NOW)
    assert result['status'] == 'stale_cache' and result['error'] == 'RegistryDataError'
    assert store['official:catalog:TWO'] == before


def test_database_errors_are_not_masked_as_stale(store, monkeypatch):
    store['official:catalog:TWO'] = cached(age=2 * 86400)

    def broken_put(key, value):
        raise RuntimeError('db down')
    monkeypatch.setattr(catalog, 'put', broken_put)
    with pytest.raises(RuntimeError, match='db down'):
        catalog.refresh('TWO', now=NOW, fetcher=ok, sleep=NO_SLEEP, clock=lambda: NOW)


def test_run_warns_and_continues_with_one_stale_market(capsys):
    def refresher(market):
        if market == 'TWO':
            return {'market': 'TWO', 'status': 'stale_cache', 'error': 'ReadTimeout',
                    'age_hours': 48.0, 'count': 900}
        return {'market': 'TW', 'status': 'updated', 'count': 1092}
    results = catalog.run(refresher=refresher)
    assert [item['status'] for item in results] == ['updated', 'stale_cache']
    assert '::warning::TWO' in capsys.readouterr().out


def test_run_fails_when_a_market_has_no_cache():
    def refresher(market):
        if market == 'TWO':
            raise requests.ReadTimeout('slow')
        return {'market': 'TW', 'status': 'updated', 'count': 1092}
    with pytest.raises(RuntimeError, match="'TWO', 'status': 'failed'"):
        catalog.run(refresher=refresher)


def test_run_does_not_swallow_programming_errors():
    def refresher(market):
        raise TypeError('bug')
    with pytest.raises(TypeError):
        catalog.run(refresher=refresher)


def test_stale_registry_still_passes_universe_audit(store, monkeypatch):
    """End to end: TWO times out, the 2-day-old registry keeps the audit verified."""
    store['official:catalog:TWO'] = cached(age=2 * 86400)
    fetch, _ = counting(requests.ReadTimeout('slow'))
    assert catalog.refresh('TW', now=NOW, fetcher=lambda *a, **k: {
        'records': [{'公司代號': '2330', '公司名稱': '台積電'}], 'complete': True},
        sleep=NO_SLEEP, clock=lambda: NOW)['status'] == 'updated'
    assert catalog.refresh('TWO', now=NOW, fetcher=fetch, sleep=NO_SLEEP,
                           clock=lambda: NOW)['status'] == 'stale_cache'
    monkeypatch.setattr(audit_job, 'get', lambda key, default=None: store.get(key, default))
    monkeypatch.setattr(audit_job, 'put', lambda key, value: store.__setitem__(key, value))
    monkeypatch.setattr(audit_job.time, 'time', lambda: NOW)
    summary = audit_job._run_audit()
    assert summary['verified'] is True
    assert summary['market_counts'] == {'TW': 1, 'TWO': 1}
    assert store['v26:universe:verified_symbols']['symbols'] == ['2330.TW', '6488.TWO']


def test_late_success_after_deadline_is_rejected():
    clock = Clock()

    def fetch(*args, **kwargs):
        clock.t = 61
        return ok()
    with pytest.raises(catalog.DownloadTimeout):
        catalog._download('TWO', fetch, NO_SLEEP, clock=clock, budget=60)


def test_timed_out_worker_is_not_overlapped(monkeypatch):
    release = threading.Event()
    calls = []

    def hang(*args, **kwargs):
        calls.append(1)
        release.wait(5)
        return ok()
    try:
        with pytest.raises(catalog.DownloadTimeout):
            catalog._download('TWO', hang, NO_SLEEP, budget=1.2)
        assert calls == [1]  # no second request while the first still runs
    finally:
        release.set()


def test_bare_value_error_is_not_masked_by_cache(store, monkeypatch):
    store['official:catalog:TWO'] = cached(age=2 * 86400)
    real = catalog.registry
    calls = []

    def buggy_registry(record, market, now=None):
        calls.append(1)
        if len(calls) == 2:  # the pre-write check, outside the download path
            raise ValueError('bug')
        return real(record, market, now)
    monkeypatch.setattr(catalog, 'registry', buggy_registry)
    with pytest.raises(ValueError, match='bug') as info:
        catalog.refresh('TWO', now=NOW, fetcher=ok, sleep=NO_SLEEP, clock=lambda: NOW)
    assert type(info.value) is ValueError


def test_stored_json_null_is_read_once(store, monkeypatch):
    reads = []
    monkeypatch.setattr(catalog, 'get', lambda key, default=None: reads.append(key))
    fetch, _ = counting(requests.ConnectTimeout('down'))
    with pytest.raises(requests.ConnectTimeout):
        catalog.refresh('TWO', now=NOW, fetcher=fetch, sleep=NO_SLEEP, clock=lambda: NOW)
    assert reads == ['official:catalog:TWO']


# Real fetch_json over a fake HTTP stream, so reasons come from the real code.
class FakeStream:
    def __init__(self, chunks, status=200, error_after=None):
        self.chunks, self.status_code, self.error_after = chunks, status, error_after
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=_resp(self.status_code))

    def iter_content(self, size):
        for i, chunk in enumerate(self.chunks):
            if self.error_after is not None and i >= self.error_after:
                raise requests.exceptions.ChunkedEncodingError('cut')
            yield chunk


def real_fetch(monkeypatch, stream_factory):
    from app.providers import bounded_http
    calls = []

    def fake_get(*args, **kwargs):
        calls.append(1)
        return stream_factory()
    monkeypatch.setattr(bounded_http.requests, 'get', fake_get)
    return bounded_http.fetch_json, calls


ROW = '{"公司代號":"6488","公司名稱":"環球晶"}'.encode()


@pytest.mark.parametrize('name,factory,attempts,error', [
    ('302', lambda: FakeStream([], status=302), 1, ResourceLimitError),
    ('empty array', lambda: FakeStream([b'[]']), 1, NoRecordsError),
    ('empty body', lambda: FakeStream([b'']), 1, NoRecordsError),
    ('size cap after first record', lambda: FakeStream([b'[' + ROW + b',' + b' ' * (9 * 1024 * 1024)]), 1,
     catalog.IncompleteRegistry),
    ('cut before first record', lambda: FakeStream([b'[{"a"', b'x'], error_after=1), 3,
     requests.exceptions.ChunkedEncodingError),
    ('cut after first record', lambda: FakeStream([b'[' + ROW + b',', b'x'], error_after=1), 3,
     catalog.IncompleteRegistry),
    ('second record malformed', lambda: FakeStream([b'[' + ROW + b',5]']), 1, catalog.RegistryDataError),
    ('server error', lambda: FakeStream([], status=503), 3, requests.HTTPError),
])
def test_real_fetch_json_classification(store, monkeypatch, name, factory, attempts, error):
    fetcher, calls = real_fetch(monkeypatch, factory)
    with pytest.raises(error):
        catalog.refresh('TWO', now=NOW, fetcher=fetcher, sleep=NO_SLEEP, clock=lambda: NOW)
    assert len(calls) == attempts, name


def test_real_fetch_json_success(store, monkeypatch):
    fetcher, calls = real_fetch(monkeypatch, lambda: FakeStream([b'[' + ROW + b']']))
    assert catalog.refresh('TWO', now=NOW, fetcher=fetcher, sleep=NO_SLEEP,
                           clock=lambda: NOW)['status'] == 'updated'


@pytest.mark.filterwarnings('ignore::RuntimeWarning')
def test_audit_cli_warns_when_unverified(monkeypatch, capsys):
    import runpy
    import app.db
    monkeypatch.setattr(app.db, 'init_db', lambda: None)
    monkeypatch.setattr(app.db, 'get', lambda key, default=None: default)
    monkeypatch.setattr(app.db, 'put', lambda key, value: None)
    monkeypatch.setattr(app.db, 'get_many', lambda keys, **kw: {})
    runpy.run_module('jobs.v26_universe_audit', run_name='__main__')
    assert '::warning::全市場母體未通過核對' in capsys.readouterr().out


def test_bare_value_error_from_fetcher_is_not_masked(store):
    store['official:catalog:TWO'] = cached(age=2 * 86400)

    def buggy(*args, **kwargs):
        raise ValueError('programming error')
    with pytest.raises(ValueError, match='programming error') as info:
        catalog.refresh('TWO', now=NOW, fetcher=buggy, sleep=NO_SLEEP, clock=lambda: NOW)
    assert type(info.value) is ValueError


def test_bare_value_error_from_parser_is_not_masked(store, monkeypatch):
    store['official:catalog:TWO'] = cached(age=2 * 86400)

    def buggy(payload):
        raise ValueError('parser bug')
    monkeypatch.setattr(catalog, 'parse_companies', buggy)
    with pytest.raises(ValueError, match='parser bug'):
        catalog.refresh('TWO', now=NOW, fetcher=ok, sleep=NO_SLEEP, clock=lambda: NOW)


def test_parse_errors_are_registry_data_errors():
    with pytest.raises(catalog.RegistryDataError):
        catalog.parse_companies([{'stock_id': '2330'}])


def test_stale_cache_is_recorded_as_a_degraded_source(store):
    from app.db import get as db_get
    store['official:catalog:TWO'] = cached(age=2 * 86400)
    fetch, _ = counting(requests.ReadTimeout('slow'))
    catalog.refresh('TWO', now=NOW, fetcher=fetch, sleep=NO_SLEEP, clock=lambda: NOW)
    health = db_get('source_health:catalog:TWO')
    assert health['last_error'] == 'ReadTimeout' and health['last_fallback_at'] == NOW
