import pytest
from jobs import v26_official_catalog as catalog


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


def test_failure_preserves_prior_catalog(monkeypatch):
    writes = []
    monkeypatch.setattr(catalog, 'get', lambda key, default=None: {})
    monkeypatch.setattr(catalog, 'put', lambda key, value: writes.append(key))
    def fail(*args, **kwargs):
        raise TimeoutError('offline')
    with pytest.raises(TimeoutError):
        catalog.refresh('TW', now=1800000000, fetcher=fail)
    assert writes == ['v26:catalog:error:TW']


def test_success_persists_provenance(monkeypatch):
    writes = {}
    monkeypatch.setattr(catalog, 'get', lambda key, default=None: {})
    monkeypatch.setattr(catalog, 'put', lambda key, value: writes.update({key: value}))
    catalog.refresh('TWO', now=1800000000,
                    fetcher=lambda *args, **kwargs: {'records': [{'公司代號': '6488', '公司名稱': '環球晶'}], 'complete': True})
    record = writes['official:catalog:TWO']
    assert record['source'] == catalog.ENDPOINTS['TWO']
    assert record['scope'] == 'OFFICIAL_COMPANY_REGISTRY'
    assert record['complete'] is False

def test_truncated_registry_rejected(monkeypatch):
    writes = {}
    monkeypatch.setattr(catalog, 'get', lambda key, default=None: {})
    monkeypatch.setattr(catalog, 'put', lambda key, value: writes.update({key: value}))
    with pytest.raises(ValueError, match='不完整'):
        catalog.refresh('TW', now=1800000000,
                        fetcher=lambda *args, **kwargs: {'records': [{'公司代號': '2330'}], 'complete': False})
    assert 'official:catalog:TW' not in writes


def _registry(now, market='TWO', age=3600):
    return {'at': now - age, 'source': catalog.ENDPOINTS[market],
            'scope': 'OFFICIAL_COMPANY_REGISTRY', 'data': {'6488': {'kind': 'STOCK', 'name': '環球晶'}}}


def test_timeout_retries_then_succeeds(monkeypatch):
    import requests
    writes = {}
    monkeypatch.setattr(catalog, 'get', lambda key, default=None: {})
    monkeypatch.setattr(catalog, 'put', lambda key, value: writes.update({key: value}))
    calls, sleeps = [], []
    def flaky(*args, **kwargs):
        calls.append(kwargs.get('socket_timeout'))
        if len(calls) < 3:
            raise requests.ReadTimeout('slow')
        return {'records': [{'公司代號': '6488', '公司名稱': '環球晶'}], 'complete': True}
    result = catalog.refresh('TWO', now=1800000000, fetcher=flaky, sleep=sleeps.append)
    assert result['status'] == 'updated'
    assert len(calls) == 3 and calls[0] == catalog.SOCKET_TIMEOUT
    assert sleeps == list(catalog.BACKOFF_SECONDS)


def test_contract_error_is_not_retried(monkeypatch):
    monkeypatch.setattr(catalog, 'get', lambda key, default=None: {})
    monkeypatch.setattr(catalog, 'put', lambda key, value: None)
    calls = []
    def bad(*args, **kwargs):
        calls.append(1)
        return {'records': [{'stock_id': '2330'}], 'complete': True}
    with pytest.raises(ValueError):
        catalog.refresh('TW', now=1800000000, fetcher=bad, sleep=lambda s: None)
    assert calls == [1]


def test_retry_stops_at_market_budget(monkeypatch):
    import requests
    monkeypatch.setattr(catalog, 'get', lambda key, default=None: {})
    monkeypatch.setattr(catalog, 'put', lambda key, value: None)
    ticks = iter([0, catalog.MARKET_BUDGET_SECONDS])
    calls = []
    def slow(*args, **kwargs):
        calls.append(1)
        raise requests.ConnectTimeout('down')
    with pytest.raises(requests.ConnectTimeout):
        catalog._download('TWO', slow, lambda s: None, clock=lambda: next(ticks))
    assert calls == [1]


def test_run_keeps_stale_cache_when_one_market_times_out(monkeypatch):
    import requests
    now = 1800000000
    store = {'official:catalog:TWO': _registry(now, age=2 * 86400)}
    monkeypatch.setattr(catalog, 'get', lambda key, default=None: store.get(key, default))
    def refresher(market, now):
        if market == 'TWO':
            raise requests.ReadTimeout('slow')
        return {'market': 'TW', 'status': 'updated', 'count': 1092}
    results = catalog.run(now=now, refresher=refresher)
    assert results[0]['status'] == 'updated'
    assert results[1]['status'] == 'stale_cache' and results[1]['error'] == 'ReadTimeout'
    assert results[1]['age_hours'] == 48.0


def test_run_fails_without_acceptable_cache(monkeypatch):
    import requests
    now = 1800000000
    store = {'official:catalog:TWO': _registry(now, age=catalog.STALE_OK_SECONDS + 1)}
    monkeypatch.setattr(catalog, 'get', lambda key, default=None: store.get(key, default))
    def refresher(market, now):
        if market == 'TWO':
            raise requests.ReadTimeout('slow')
        return {'market': 'TW', 'status': 'updated', 'count': 1092}
    with pytest.raises(RuntimeError, match='TWO'):
        catalog.run(now=now, refresher=refresher)


def test_cache_with_wrong_source_or_empty_data_not_usable():
    now = 1800000000
    wrong = dict(_registry(now), source='https://example.invalid')
    empty = dict(_registry(now), data={})
    assert catalog.usable_cache('TWO', now, wrong) is None
    assert catalog.usable_cache('TWO', now, empty) is None
    assert catalog.usable_cache('TWO', now, _registry(now)) == 3600
