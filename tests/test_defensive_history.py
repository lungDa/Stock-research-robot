from datetime import date, datetime
from unittest.mock import Mock

import pytest

from app.db import get, put
from app.services.freshness import TAIPEI
from jobs import refresh_defensive_history as history


def bar(day, code='2330'):
    return {'date': day, 'stock_id': code, 'open': '100', 'close': '102'}


@pytest.fixture
def stored_calendar():
    for year in range(2020, 2026):
        put(f'recommendations:calendar:{year}', {'year': year, 'closed': [], 'opened': []})


def test_coverage_reports_gaps_and_checks_company(stored_calendar):
    start, end = date(2020, 1, 6), date(2025, 1, 6)
    payload = {'status': 200, 'data': [bar('2025-01-03'), bar('2025-01-06')]}
    result = history.parse(payload, '2330.TW', start, end, get)
    assert result['coverage']['5']['observed'] == 2
    assert 0 < result['coverage']['5']['ratio'] < .01
    payload['data'].append(bar('2025-01-06', '2317'))
    with pytest.raises(ValueError, match='company mismatch'):
        history.parse(payload, '2330.TW', start, end, get)


def test_worker_reuses_same_close_and_preserves_history_on_provider_failure(monkeypatch, stored_calendar):
    monkeypatch.setenv('FINMIND_TOKEN', 'fixture')
    now = datetime(2025, 1, 6, 19, tzinfo=TAIPEI)
    monkeypatch.setattr(history, 'local_now', lambda: now)
    window = {'start':'2020-01-06', 'end':'2025-01-06'}
    put(history.STAGING + '2330.TW:' + history.DATASET, {
        'coverage_windows':[window], 'records':[{'date':'2025-01-06','open':100,'close':102}]})
    for feed in list(history.FEEDS)[:-1]:
        put(history.STAGING + '2330.TW:' + feed, {'coverage_windows':[window], 'records':[],
                                                    'catalog_contract':history.CATALOG_CONTRACT})
    fetch = Mock(side_effect=[{'status':200,'data':[]}, {'status':429}])
    monkeypatch.setattr(history, 'fetch_json', fetch)
    assert history.run(['2330.TW'])['symbols']['2330.TW']['state'] == 'updated'
    assert history.run(['2330.TW'])['symbols']['2330.TW']['state'] == 'cached'
    assert fetch.call_count == 1
    original = get(history.PREFIX + '2330.TW')
    assert original['raw_rows'][0]['close'] == 102
    assert original['source'] == history.SOURCE
    now = now.replace(day=7)
    assert history.run(['2330.TW'])['symbols']['2330.TW']['error_code'] == 'http_429'
    assert get(history.PREFIX + '2330.TW') == original
    assert get('annual:source:finmind')['next_attempt'] > 0


def test_free_windows_resume_without_publishing_incomplete_history(monkeypatch, stored_calendar):
    monkeypatch.setenv('FINMIND_TOKEN', 'fixture')
    monkeypatch.setattr(history, 'local_now', lambda: datetime(2025, 1, 6, 19, tzinfo=TAIPEI))
    # A call now keeps going through windows; the provider stops it after the first one.
    fetch = Mock(side_effect=[{'status':200,'data':[bar('2020-01-06')]}, {'status':500}])
    monkeypatch.setattr(history, 'fetch_json', fetch)
    result = history.run(['2330.TW'])
    assert result['symbols']['2330.TW']['state'] == 'failed'
    assert get(history.PREFIX + '2330.TW') is None
    first = fetch.call_args_list[0].args[1]
    assert first['dataset'] == 'TaiwanStockPrice'
    second = fetch.call_args_list[1].args[1]
    assert date.fromisoformat(second['start_date']) > date.fromisoformat(first['end_date'])


def test_assemble_adjusts_open_and_close_and_rejects_missing_event_coverage(stored_calendar):
    start, end = date(2020, 1, 6), date(2025, 1, 6)
    window = {'start':str(start),'end':str(end)}
    feed = next(iter(history.FEEDS))
    states = {name:{'coverage_windows':[window],'records':[]} for name in history.FEEDS}
    states[history.DATASET] = {'coverage_windows':[window], 'records':[
        {'date':'2025-01-03','open':98,'close':100},
        {'date':'2025-01-06','open':49,'close':51}]}
    states[feed]['records'] = [{'date':'2025-01-06','before':100,'after':50,'feed':feed}]
    result = history.assemble('2330.TW', start, end, states, get)
    assert result['rows'][0] == {'date':'2025-01-03','open':49,'close':50}
    assert result['raw_rows'][0]['close'] == 100
    assert result['coverage']['5']['observed'] == 2
    states[feed]['coverage_windows'] = []
    assert history.assemble('2330.TW', start, end, states, get) is None


def test_missing_historical_calendar_is_filled_before_provider_call(monkeypatch):
    monkeypatch.setenv('FINMIND_TOKEN', 'fixture')
    monkeypatch.setattr(history, 'local_now', lambda: datetime(2025, 1, 6, 19, tzinfo=TAIPEI))
    calendar = Mock()
    fetch = Mock()
    monkeypatch.setattr(history, 'calendar', calendar)
    monkeypatch.setattr(history, 'fetch_json', fetch)
    assert history.run(['2330.TW']) == {'state': 'calendar_updated', 'year': 2025}
    calendar.assert_called_once_with(2025)
    fetch.assert_not_called()


def test_catalog_request_does_not_send_unsupported_company_parameters():
    assert history.request_parameters('TaiwanStockSplitPrice','2330.TW','2020-01-06','2025-01-06') == {
        'dataset':'TaiwanStockSplitPrice'}
    assert history.request_parameters('TaiwanStockParValueChange','2330.TW','2020-01-06','2025-01-06') == {
        'dataset':'TaiwanStockParValueChange','start_date':'2020-01-06'}
    assert history.request_parameters('TaiwanStockPrice','2330.TW','2020-01-06','2025-01-06')['data_id'] == '2330'


def test_catalog_cache_is_shared_without_another_provider_request(monkeypatch, stored_calendar):
    monkeypatch.setenv('FINMIND_TOKEN', 'fixture')
    monkeypatch.setattr(history, 'local_now', lambda: datetime(2025,1,6,19,tzinfo=TAIPEI))
    window = {'start':'2020-01-06','end':'2025-01-06'}
    feed = 'TaiwanStockSplitPrice'
    for symbol in ('2330.TW','2317.TW'):
        for name in (history.DATASET, *history.FEEDS):
            if name == feed:
                continue
            put(history.STAGING + symbol + ':' + name, {
                'coverage_windows':[window], 'records':([{'date':'2025-01-06','open':100,'close':102}]
                                                         if name == history.DATASET else []),
                'catalog_contract':history.CATALOG_CONTRACT})
    fetch = Mock(return_value={'status':200,'data':[{'stock_id':'9999','date':'2025-01-06'}]})
    monkeypatch.setattr(history,'fetch_json',fetch)
    result = history.run(['2330.TW','2317.TW'])
    assert fetch.call_count == 1
    assert all(row['state']=='updated' for row in result['symbols'].values())


def test_repeated_contract_failure_backs_off_and_names_the_check(monkeypatch, stored_calendar):
    """A response that fails the same check (e.g. a 0 price on a no-trade day) is not retried
    hourly forever: 1 h, 6 h, 24 h, then 72 h. The result names which check failed."""
    import time
    monkeypatch.setenv('FINMIND_TOKEN', 'fixture')
    monkeypatch.setattr(history, 'local_now', lambda: datetime(2025, 1, 6, 19, tzinfo=TAIPEI))
    zero = {'date': '2020-01-07', 'stock_id': '1213', 'open': '0', 'close': '0'}
    fetch = Mock(return_value={'status': 200, 'data': [zero]})
    monkeypatch.setattr(history, 'fetch_json', fetch)
    key = history.STAGING + '1213.TW:' + history.DATASET
    clock = [time.time()]
    monkeypatch.setattr(history.time, 'time', lambda: clock[0])
    waits = []
    for _ in range(5):
        row = history.run(['1213.TW'])['symbols']['1213.TW']
        assert row['state'] == 'failed' and row['error_code'] == 'contract'
        assert '無成交日' in row['reason']
        state = get(key)
        waits.append(round((state['next_attempt'] - clock[0]) / 3600))
        clock[0] = state['next_attempt'] + 1
    assert waits == [1, 6, 24, 72, 72] and fetch.call_count == 5


def test_network_failure_keeps_the_hourly_retry(monkeypatch, stored_calendar):
    import requests
    import time
    monkeypatch.setenv('FINMIND_TOKEN', 'fixture')
    monkeypatch.setattr(history, 'local_now', lambda: datetime(2025, 1, 6, 19, tzinfo=TAIPEI))
    monkeypatch.setattr(history, 'fetch_json', Mock(side_effect=requests.Timeout()))
    key = history.STAGING + '1213.TW:' + history.DATASET
    put(key, {'contract_failures': 2})
    row = history.run(['1213.TW'])['symbols']['1213.TW']
    state = get(key)
    assert row['error_code'] == 'timeout' and 'repeats' not in row
    assert state['contract_failures'] == 2  # Kept: a later contract failure still waits 24 h.
    assert round((state['next_attempt'] - time.time()) / 3600) == 1


def test_no_trade_session_with_zero_prices_and_volume_is_skipped_not_a_failure(stored_calendar):
    """1213.TW (12-22 log): FinMind lists days it did not trade with open/close 0 and volume 0.
    Those are no-trade sessions; any other 0 price is still refused."""
    start, end = date(2025, 1, 2), date(2025, 1, 6)
    traded = {'date': '2025-01-06', 'stock_id': '1213', 'open': '10', 'close': '10.5',
              'Trading_Volume': 1000, 'Trading_money': 10500}
    idle = {'date': '2025-01-03', 'stock_id': '1213', 'open': 0, 'close': 0, 'max': 0, 'min': 0,
            'Trading_Volume': 0, 'Trading_money': 0}
    rows = history.price_rows({'status': 200, 'data': [idle, traded]}, '1213.TW', start, end, get)
    assert list(rows) == [date(2025, 1, 6)]
    # Every price 0 with no trading evidence (volume/value 0 or absent) is idle.
    for idle_shape in ({k: v for k, v in idle.items() if k != 'Trading_Volume'},
                       {k: v for k, v in idle.items() if k not in ('Trading_Volume', 'Trading_money')}):
        rows = history.price_rows({'status': 200, 'data': [idle_shape, traded]}, '1213.TW', start, end, get)
        assert list(rows) == [date(2025, 1, 6)]
    # open/close 0 without volume: also idle, even when high/low are missing.
    bare = {'date': '2025-01-03', 'stock_id': '1213', 'open': 0, 'close': 0, 'Trading_Volume': 0}
    assert list(history.price_rows({'status': 200, 'data': [bare, traded]}, '1213.TW', start, end, get)) == [
        date(2025, 1, 6)]
    for bad in ({**idle, 'open': 10}, {**idle, 'max': 11, 'min': 9, 'Trading_Volume': 5},
                {**idle, 'Trading_Volume': 5}, {**idle, 'Trading_money': 100},
                {'date': '2025-01-03', 'stock_id': '1213', 'open': 0, 'close': 0},
                {**idle, 'max': 11, 'min': 9, 'Trading_Volume': 0, 'Trading_money': 100}):
        with pytest.raises(ValueError, match='invalid adjusted price') as caught:
            history.price_rows({'status': 200, 'data': [bad, traded]}, '1213.TW', start, end, get)
        assert set(caught.value.shape) >= {'open', 'max', 'min', 'close', 'Trading_Volume'}


def test_one_call_extends_every_source_to_the_new_session(monkeypatch, stored_calendar):
    """1210.TW (12-21/22 logs): each new session needs all five sources extended by a day, but a
    call advanced only one, so 3 calls a day never caught up (completed_feeds 1 -> 3 -> 1)."""
    monkeypatch.setenv('FINMIND_TOKEN', 'fixture')
    monkeypatch.setattr(history, 'local_now', lambda: datetime(2025, 1, 7, 19, tzinfo=TAIPEI))
    window = {'start': '2020-01-06', 'end': '2025-01-06'}
    for name in (history.DATASET, *history.FEEDS):
        put(history.STAGING + '1210.TW:' + name, {
            'coverage_windows': [window], 'catalog_contract': history.CATALOG_CONTRACT,
            'records': [{'date': '2025-01-06', 'open': 50, 'close': 51}] if name == history.DATASET else []})
    def fetch(url, params, **k):
        if params['dataset'] == history.DATASET:
            return {'status': 200, 'data': [{'date': '2025-01-07', 'stock_id': '1210', 'open': '51', 'close': '52'}]}
        if params['dataset'] in history.CATALOG_FEEDS:
            return {'status': 200, 'data': [{'stock_id': '9999', 'date': '2025-01-07'}]}
        return {'status': 200, 'data': []}
    calls = Mock(side_effect=fetch)
    monkeypatch.setattr(history, 'fetch_json', calls)
    row = history.run(['1210.TW'])['symbols']['1210.TW']
    assert row['state'] == 'updated', row
    assert get(history.PREFIX + '1210.TW')['as_of'] == '2025-01-07'
    assert history.run(['1210.TW'])['symbols']['1210.TW']['state'] == 'cached'


def test_catalog_catch_up_fetches_the_whole_span_not_one_empty_day(monkeypatch, stored_calendar):
    """1210.TW (12-23 log): after #166 the par value catalog was requested for the one new day
    only; FinMind had no market-wide event that day, the empty answer failed the catalog check,
    and the stored catalog would have been replaced by one day anyway."""
    monkeypatch.setenv('FINMIND_TOKEN', 'fixture')
    monkeypatch.setattr(history, 'local_now', lambda: datetime(2025, 1, 7, 19, tzinfo=TAIPEI))
    window = {'start': '2020-01-06', 'end': '2025-01-06'}
    for name in (history.DATASET, *history.FEEDS):
        put(history.STAGING + '1210.TW:' + name, {
            'coverage_windows': [window], 'catalog_contract': history.CATALOG_CONTRACT,
            'records': [{'date': '2025-01-06', 'open': 50, 'close': 51}] if name == history.DATASET else []})
    asked = []
    def fetch(url, params, **k):
        asked.append(params)
        if params['dataset'] == history.DATASET:
            return {'status': 200, 'data': [{'date': '2025-01-07', 'stock_id': '1210', 'open': '51', 'close': '52'}]}
        if params['dataset'] == 'TaiwanStockParValueChange':
            # Only events before the new day: a one-day request would have been empty.
            data = [{'stock_id': '9999', 'date': '2023-05-02'}] if params['start_date'] <= '2023-05-02' else []
            return {'status': 200, 'data': data}
        if params['dataset'] in history.CATALOG_FEEDS:
            return {'status': 200, 'data': [{'stock_id': '9999', 'date': '2022-01-03'}]}
        return {'status': 200, 'data': []}
    monkeypatch.setattr(history, 'fetch_json', Mock(side_effect=fetch))
    row = history.run(['1210.TW'])['symbols']['1210.TW']
    assert row['state'] == 'updated', row
    par = [p for p in asked if p['dataset'] == 'TaiwanStockParValueChange']
    assert par and all(p['start_date'] < '2025-01-07' for p in par)
    stored = get(history.CATALOG_PREFIX + 'TaiwanStockParValueChange')
    assert stored['coverage_windows'][0]['end'] == '2025-01-07'
    assert stored['coverage_windows'][0]['start'] < '2021-01-01'


def test_an_oversized_catalog_cools_down_for_every_symbol_and_keeps_the_stored_copy(monkeypatch, stored_calendar):
    monkeypatch.setenv('FINMIND_TOKEN', 'fixture')
    monkeypatch.setattr(history, 'local_now', lambda: datetime(2025, 1, 7, 19, tzinfo=TAIPEI))
    window = {'start': '2020-01-06', 'end': '2025-01-06'}
    old = {'records': [{'stock_id': '9999', 'date': '2022-01-03'}], 'coverage_windows': [window],
           'catalog_contract': history.CATALOG_CONTRACT}
    for feed in history.CATALOG_FEEDS:
        put(history.CATALOG_PREFIX + feed, old)
    for symbol in ('1210.TW', '1215.TW'):
        for name in (history.DATASET, *history.FEEDS):
            put(history.STAGING + symbol + ':' + name, {
                'coverage_windows': [window], 'catalog_contract': history.CATALOG_CONTRACT,
                'records': [{'date': '2025-01-06', 'open': 50, 'close': 51}] if name == history.DATASET else []})
    asked = []
    def fetch(url, params, **k):
        asked.append(params['dataset'])
        if params['dataset'] in history.CATALOG_FEEDS:
            raise history.ResourceLimitError('too big')
        if params['dataset'] == history.DATASET:
            return {'status': 200, 'data': [{'date': '2025-01-07', 'stock_id': params['data_id'],
                                             'open': '51', 'close': '52'}]}
        return {'status': 200, 'data': []}
    monkeypatch.setattr(history, 'fetch_json', Mock(side_effect=fetch))
    out = history.run(['1210.TW', '1215.TW'])['symbols']
    assert out['1210.TW']['reason'] == 'catalog_exceeded_budget'
    assert out['1215.TW']['state'] == 'cooldown'
    assert sum(d in history.CATALOG_FEEDS for d in asked) == 1
    for feed in history.CATALOG_FEEDS:
        assert get(history.CATALOG_PREFIX + feed) == old


def test_budget_stop_names_the_cap_and_keeps_the_defensive_slot(monkeypatch, stored_calendar):
    from app.db import budget_used, reserve_budget
    from app.services.freshness import local_now
    monkeypatch.setenv('FINMIND_TOKEN', 'fixture')
    monkeypatch.setattr(history, 'local_now', lambda: datetime(2025, 1, 6, 19, tzinfo=TAIPEI))
    fetch = Mock(return_value={'status': 200, 'data': []})
    monkeypatch.setattr(history, 'fetch_json', fetch)
    day = str(local_now().date())
    for _ in range(history.FINMIND_DAILY):
        reserve_budget('finmind:' + day, history.FINMIND_DAILY)
    row = history.run(['1213.TW'])['symbols']['1213.TW']
    assert row == {'state': 'budget', 'budget': 'finmind'} and fetch.call_count == 0
    assert budget_used('defensive_history:' + day) == 0


def test_quota_402_starts_the_shared_cool_down(monkeypatch, stored_calendar):
    class Limit(Exception):
        status = 402
    monkeypatch.setenv('FINMIND_TOKEN', 'fixture')
    monkeypatch.setattr(history, 'local_now', lambda: datetime(2025, 1, 6, 19, tzinfo=TAIPEI))
    monkeypatch.setattr(history, 'fetch_json', Mock(side_effect=Limit()))
    row = history.run(['1213.TW'])['symbols']['1213.TW']
    assert row['error_code'] == 'http_402' and get('annual:source:finmind')['next_attempt'] > 0
