from app.services.line_cards import visible_text
"""LINE wording for 資料不足, data-gap notifications, and shared event catalogs. Synthetic data only."""
from unittest.mock import Mock
import pytest
from app.db import get, put
from app.services.grade_text import gap_note, grade_text


def patch_rated(monkeypatch, fn):
    """notify rates a block with rated_many; route each item through fn(d, user)."""
    from jobs import notify
    monkeypatch.setattr(notify, 'rated_many', lambda items, user, config=None: [fn(d, user) for d in items])


def row(grade, checks, states=None, market_usable=True):
    return {'rating': {'grade': grade, 'checks': checks, 'market_usable': market_usable},
            'data_quality': {'rule_fields': [{'metric': m, 'state': s} for m, s in (states or {}).items()]}}


def check(metric, passed):
    return {'metric': metric, 'label': metric, 'passed': passed}


def test_grade_text_names_pending_and_unsourced_items():
    r = row('資料不足', [check('eps_latest', True), check('price_ma20', None), check('ma20_ma60', None),
                        check('expense_pct', None)],
            {'price_ma20': 'adjustment_missing', 'ma20_ma60': 'adjustment_missing', 'expense_pct': 'unsupported'})
    assert grade_text(r) == '資料不足（待補 還原均線；無自動來源 ETF費用率）'


def test_grade_text_leaves_real_grades_and_flags_stale_market():
    assert grade_text(row('買', [check('price_ma20', None)])) == '買'
    stale = row('資料不足', [check('price_ma20', None)], market_usable=False)
    assert gap_note(stale) == '行情未更新；待補 還原均線'
    assert grade_text({'rating': {'grade': '資料不足', 'checks': [], 'reason': '商品分類不明'}}) == '資料不足（商品分類未確認）'
    assert grade_text({}) == '資料不足'


def test_watch_digest_line_explains_gap():
    from jobs import watch_digest
    data = {'symbol': '2330.TW', 'name': '測試', 'price': 10.0, 'currency': 'TWD', 'date': '2026-12-08', 'history': [],
            **row('資料不足', [check('price_ma20', None)], {'price_ma20': 'adjustment_missing'})}
    text = watch_digest.report('U1', '2026-12-08', ['2330.TW'], {'2330.TW': data})
    assert '資料不足（待補 還原均線）' in text


def test_data_gap_is_not_pushed_and_keeps_last_real_grade(monkeypatch):
    from tests.test_jobs import setup_signals
    from app.services.multifactor import DEFAULT, config_hash
    notify = setup_signals(monkeypatch); calls = []
    monkeypatch.setattr(notify, 'push', lambda *a: calls.append(a))
    key = 'signal:state:Ualice:2330.TW'
    put(key, {'grade': '觀望', 'config_hash': config_hash(DEFAULT)})
    patch_rated(monkeypatch, lambda d, u: {**d, 'rating': {'grade': '資料不足', 'score': None, 'coverage': 50, 'checks': []}})
    notify.run()
    assert not calls and get(key)['grade'] == '觀望'
    # When data returns with the same grade, nothing is pushed either.
    patch_rated(monkeypatch, lambda d, u: {**d, 'rating': {'grade': '觀望', 'score': 50, 'coverage': 100, 'checks': []}})
    notify.run()
    assert not calls


def test_legacy_gap_baseline_is_replaced_without_push(monkeypatch):
    from tests.test_jobs import setup_signals
    from app.services.multifactor import DEFAULT, config_hash
    notify = setup_signals(monkeypatch); calls = []
    monkeypatch.setattr(notify, 'push', lambda *a: calls.append(a))
    key = 'signal:state:Ualice:2330.TW'
    put(key, {'grade': '資料不足', 'config_hash': config_hash(DEFAULT)})
    patch_rated(monkeypatch, lambda d, u: {**d, 'rating': {'grade': '觀望', 'score': 50, 'coverage': 100, 'checks': []}})
    notify.run()
    assert not calls and get(key)['grade'] == '觀望'
    # A later upgrade is reported against the real baseline.
    patch_rated(monkeypatch, lambda d, u: {**d, 'rating': {'grade': '買', 'score': 70, 'coverage': 100, 'checks': []}})
    notify.run()
    assert len(calls) == 1 and '觀望 → 買' in visible_text(calls[0][1])


def test_catalog_compaction_isolates_bad_company_rows():
    from app.providers.corporate_actions import compact_catalog
    rows = [{'stock_id': '2330', 'date': '2026-09-01', 'before_price': 100, 'after_price': 50},
            {'stock_id': '2317', 'date': '2026-09-02', 'before_price': 0, 'after_price': 50},
            {'stock_id': '1101', 'date': '2020-01-01', 'before_price': 10, 'after_price': 5}]
    events, invalid = compact_catalog('TaiwanStockSplitPrice', rows, '2026-06-01', '2026-12-09')
    assert events == {'2330': [{'date': '2026-09-01', 'before': 100.0, 'after': 50.0, 'feed': 'TaiwanStockSplitPrice'}]}
    assert invalid == ['2317']
    with pytest.raises(ValueError):
        compact_catalog('TaiwanStockSplitPrice', [{'date': '2026-09-01'}], '2026-06-01', '2026-12-09')


def test_feed_state_reads_shared_catalog_and_refuses_invalid_company():
    from app.providers.corporate_actions import feed_state, catalog_key, CATALOG_CONTRACT
    good = {'status': 'ok', 'coverage_windows': [{'start': 'a', 'end': 'b'}], 'catalog_contract': CATALOG_CONTRACT,
            'events': {'2330': [{'date': 'x'}]}, 'invalid': ['2317']}
    docs = {catalog_key('TaiwanStockSplitPrice'): good,
            catalog_key('TaiwanStockParValueChange'): {**good, 'events': None}}
    read = lambda k, d=None: docs.get(k, d)
    assert feed_state(read, '2330.TW', 'TaiwanStockSplitPrice')['events'] == [{'date': 'x'}]
    assert feed_state(read, '1101.TW', 'TaiwanStockSplitPrice')['events'] == []
    assert feed_state(read, '2317.TW', 'TaiwanStockSplitPrice')['status'] == 'invalid'
    # A document without the expected schema never means "no events".
    assert feed_state(read, '2330.TW', 'TaiwanStockParValueChange') == {}
    docs[catalog_key('TaiwanStockParValueChange')] = {**good, 'catalog_contract': None}
    assert feed_state(read, '2330.TW', 'TaiwanStockParValueChange') == {}


def test_worker_fetches_catalogs_once_for_many_symbols_and_skips_fresh(monkeypatch):
    from jobs import refresh_corporate_actions as worker
    from app.providers.corporate_actions import CATALOG_FEEDS
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    from tests.test_price_integrity import finmind_stub
    loader = Mock(side_effect=finmind_stub)
    monkeypatch.setattr(worker, 'fetch_json', loader)
    result = worker.run(['2330.TW', '2317.TW', '1101.TW'], max_requests=30)
    assert result['action_requests'] == 2 + 3 * 2 and result['pending_feeds'] == 0
    datasets = [c.args[1]['dataset'] for c in loader.call_args_list]
    assert all(datasets.count(f) == 1 for f in CATALOG_FEEDS)
    again = worker.run(['2330.TW', '2317.TW', '1101.TW'], max_requests=30)
    assert again['action_requests'] == 0 and again['skipped_fresh'] == 8


def test_worker_reports_pending_when_request_limit_stops_it(monkeypatch):
    from jobs import refresh_corporate_actions as worker
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    from tests.test_price_integrity import finmind_stub
    monkeypatch.setattr(worker, 'fetch_json', Mock(side_effect=finmind_stub))
    result = worker.run(['2330.TW', '2317.TW'], max_requests=3)
    assert result['action_requests'] == 3 and result['stop_reason'] == 'request_limit'
    assert result['pending_feeds'] == 3


def test_empty_catalog_is_a_failure_and_never_certifies(monkeypatch):
    from jobs import refresh_corporate_actions as worker
    from app.providers.corporate_actions import catalog_key, feed_state
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    monkeypatch.setattr(worker, 'fetch_json', Mock(return_value={'status': 200, 'data': []}))
    result = worker.run(['2330.TW'], max_requests=2)
    assert result['failed_feeds'] == 2
    assert feed_state(get, '2330.TW', 'TaiwanStockSplitPrice') == {}
    assert 'coverage_windows' not in (get(catalog_key('TaiwanStockSplitPrice')) or {})


@pytest.mark.parametrize('http', [True, False])
def test_throttling_stops_the_run_and_sets_cooldown(monkeypatch, http):
    import requests
    from jobs import refresh_corporate_actions as worker
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    if http:
        response = requests.Response(); response.status_code = 429
        loader = Mock(side_effect=requests.HTTPError(response=response))
    else:
        loader = Mock(return_value={'status': 429, 'data': []})
    monkeypatch.setattr(worker, 'fetch_json', loader)
    result = worker.run(['2330.TW'], max_requests=10)
    assert loader.call_count == 1 and result['stop_reason'] == 'source_cooldown'
    assert get('annual:source:finmind')['next_attempt'] > 0


def test_morning_download_certifies_only_through_yesterday():
    from datetime import datetime
    from app.services.freshness import TAIPEI
    from jobs.refresh_corporate_actions import certified_end
    assert str(certified_end(datetime(2026, 12, 9, 6, tzinfo=TAIPEI))) == '2026-12-08'
    assert str(certified_end(datetime(2026, 12, 9, 18, 17, tzinfo=TAIPEI))) == '2026-12-09'


def test_failing_symbol_does_not_starve_others(monkeypatch):
    from jobs import refresh_corporate_actions as worker
    from tests.test_price_integrity import finmind_stub
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    def flaky(url, params, **kw):
        if params.get('data_id') == '2330':
            raise TimeoutError()
        return finmind_stub(url, params, **kw)
    monkeypatch.setattr(worker, 'fetch_json', Mock(side_effect=flaky))
    first = worker.run(['2330.TW', '2317.TW'], max_requests=4)
    assert first['failed_feeds'] == 2 and first['action_requests'] == 4
    # 2330 waits an hour; the next run serves 2317 instead of retrying 2330.
    second = worker.run(['2330.TW', '2317.TW'], max_requests=4)
    assert second['failed_feeds'] == 0 and second['action_requests'] == 2


@pytest.mark.parametrize('grade', ['觀望', '買', '強力買'])
def test_legacy_gap_recovery_is_silent_for_every_grade(monkeypatch, grade):
    from tests.test_jobs import setup_signals
    from app.services.multifactor import DEFAULT, config_hash
    notify = setup_signals(monkeypatch); calls = []
    monkeypatch.setattr(notify, 'push', lambda *a: calls.append(a))
    key = 'signal:state:Ualice:2330.TW'
    put(key, {'grade': '資料不足', 'config_hash': config_hash(DEFAULT)})
    patch_rated(monkeypatch, lambda d, u: {**d, 'rating': {'grade': grade, 'score': 90, 'coverage': 100, 'checks': []}})
    notify.run()
    assert not calls and get(key)['grade'] == grade


def test_gap_between_real_grades_sends_once(monkeypatch):
    from tests.test_jobs import setup_signals
    from app.services.multifactor import DEFAULT, config_hash
    notify = setup_signals(monkeypatch); calls = []
    monkeypatch.setattr(notify, 'push', lambda *a: calls.append(a))
    key = 'signal:state:Ualice:2330.TW'
    put(key, {'grade': '觀望', 'config_hash': config_hash(DEFAULT)})
    for grade in ('資料不足', '買', '買'):
        patch_rated(monkeypatch, lambda d, u, g=grade: {**d, 'rating': {'grade': g, 'score': 70, 'coverage': 100, 'checks': []}})
        notify.run()
    assert len(calls) == 1 and '觀望 → 買' in visible_text(calls[0][1])


def test_queued_gap_message_is_retired(monkeypatch):
    from tests.test_jobs import setup_signals
    from app.services.multifactor import DEFAULT, config_hash
    notify = setup_signals(monkeypatch); calls = []
    monkeypatch.setattr(notify, 'push', lambda *a: calls.append(a))
    key = 'signal:state:Ualice:2330.TW'
    day = notify.local_now().date().isoformat()
    import time
    put(key, {'grade': '觀望', 'config_hash': config_hash(DEFAULT),
              'pending': {'day': day, 'created_at': time.time(), 'retry_key': 'k', 'grade': '資料不足',
                          'config_hash': config_hash(DEFAULT), 'text': 'x', 'last_attempt': 0}})
    patch_rated(monkeypatch, lambda d, u: {**d, 'rating': {'grade': '觀望', 'score': 50, 'coverage': 100, 'checks': []}})
    notify.run()
    assert not calls and 'pending' not in get(key) and get(key)['grade'] == '觀望'


def test_par_value_catalog_is_requested_from_fixed_history_start(monkeypatch):
    from jobs import refresh_corporate_actions as worker
    from app.providers.corporate_actions import CATALOG_SINCE
    from tests.test_price_integrity import finmind_stub
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    loader = Mock(side_effect=finmind_stub)
    monkeypatch.setattr(worker, 'fetch_json', loader)
    worker.run(['2330.TW'], max_requests=2)
    params = {c.args[1]['dataset']: c.args[1] for c in loader.call_args_list}
    assert params['TaiwanStockParValueChange']['start_date'] == CATALOG_SINCE


def test_corporate_requests_respect_their_daily_share(monkeypatch):
    from jobs import refresh_corporate_actions as worker
    from tests.test_price_integrity import finmind_stub
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    monkeypatch.setattr(worker, 'CORPORATE_DAILY_SHARE', 3)
    monkeypatch.setattr(worker, 'fetch_json', Mock(side_effect=finmind_stub))
    result = worker.run(['2330.TW', '2317.TW'], max_requests=30)
    assert result['action_requests'] == 3 and result['stop_reason'] == 'corporate_share'


def test_catalog_with_only_malformed_history_is_rejected():
    from app.providers.corporate_actions import compact_catalog
    with pytest.raises(ValueError):
        compact_catalog('TaiwanStockSplitPrice', [{'stock_id': '2330', 'date': '2020-01-01'}], '2026-06-01', '2026-12-09')
    events, invalid = compact_catalog('TaiwanStockSplitPrice',
        [{'stock_id': '2330', 'date': '2020-01-01'},
         {'stock_id': '1101', 'date': '2020-01-01', 'before_price': 10, 'after_price': 5}], '2026-06-01', '2026-12-09')
    assert events == {} and invalid == ['2330']


def test_failing_symbol_yields_after_cooldown_on_real_schedule(monkeypatch):
    import time as clock
    from jobs import refresh_corporate_actions as worker
    from tests.test_price_integrity import finmind_stub
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    seen = []
    def flaky(url, params, **kw):
        seen.append(params.get('data_id'))
        if params.get('data_id') == '2330':
            raise TimeoutError()
        return finmind_stub(url, params, **kw)
    monkeypatch.setattr(worker, 'fetch_json', Mock(side_effect=flaky))
    worker.run(['2330.TW', '2317.TW'], max_requests=4)  # catalogs + 2330 fails
    later = clock.time() + 5 * 3600
    monkeypatch.setattr(worker.time, 'time', lambda: later)
    worker.run(['2330.TW', '2317.TW'], max_requests=2)
    assert seen[-2:] == ['2317', '2317']


def test_catalog_invalid_market_symbol_releases_cursor(monkeypatch):
    from jobs import refresh_corporate_actions as worker
    from app.providers.corporate_actions import CATALOG_FEEDS, FEEDS
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    def stub(url, params, **kw):
        if params['dataset'] in CATALOG_FEEDS:
            b, a = FEEDS[params['dataset']]
            return {'status': 200, 'data': [{'stock_id': '9999', 'date': '2016-01-04', b: 10, a: 5},
                                            {'stock_id': '1101', 'date': '2016-01-04', b: 0, a: 5}]}
        return {'status': 200, 'data': []}
    monkeypatch.setattr(worker, 'fetch_json', Mock(side_effect=stub))
    monkeypatch.setattr(worker, 'requested', lambda: [])
    monkeypatch.setattr(worker, 'member_users', lambda: [])
    monkeypatch.setattr('app.providers.universe.load', lambda: ['1101.TW', '2330.TW'])
    put('corporate:market_cursor', {'value': 0})
    result = worker.run(max_requests=10)
    assert result['catalog_invalid_symbols'] == ['1101.TW']
    assert get('corporate:market_cursor')['value'] == 1


def test_recent_failures_go_behind_expired_coverage(monkeypatch):
    import time as clock
    from jobs import refresh_corporate_actions as worker
    from app.providers.corporate_actions import SYMBOL_FEEDS
    from tests.test_price_integrity import finmind_stub
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    worker_seen = []
    def stub(url, params, **kw):
        worker_seen.append(params.get('data_id'))
        if params.get('data_id') == '2330':
            raise TimeoutError()
        return finmind_stub(url, params, **kw)
    monkeypatch.setattr(worker, 'fetch_json', Mock(side_effect=stub))
    for feed in SYMBOL_FEEDS:  # 2317 has expired (old) coverage
        put('corporate:feed:2317.TW:' + feed, {'status': 'ok', 'events': [],
            'coverage_windows': [{'start': '2026-01-01', 'end': '2026-02-01'}]})
    worker.run(['2330.TW', '2317.TW'], max_requests=4)  # catalogs + 2330 fails
    later = clock.time() + 2 * 3600
    monkeypatch.setattr(worker.time, 'time', lambda: later)
    worker.run(['2330.TW', '2317.TW'], max_requests=2)
    assert worker_seen[-2:] == ['2317', '2317']


def test_legacy_company_coverage_is_refetched_and_not_trusted(monkeypatch):
    from jobs import refresh_corporate_actions as worker
    from app.providers.corporate_actions import SYMBOL_FEEDS, feed_state
    from tests.test_price_integrity import finmind_stub
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    today = worker.local_now().date().isoformat()
    for feed in SYMBOL_FEEDS:  # written by the old worker: no certification contract
        put('corporate:feed:2330.TW:' + feed, {'status': 'ok', 'events': [],
            'coverage_windows': [{'start': '2026-01-01', 'end': today}]})
    assert feed_state(get, '2330.TW', SYMBOL_FEEDS[0]) == {}
    loader = Mock(side_effect=finmind_stub)
    monkeypatch.setattr(worker, 'fetch_json', loader)
    worker.run(['2330.TW'], max_requests=10)
    assert sum(1 for c in loader.call_args_list if c.args[1].get('data_id') == '2330') == 2


def test_catalog_with_unrecognised_company_id_is_rejected():
    from app.providers.corporate_actions import compact_catalog
    with pytest.raises(ValueError):
        compact_catalog('TaiwanStockSplitPrice',
            [{'stock_id': '2330.TW', 'date': '2026-09-01', 'before_price': 10, 'after_price': 5}], '2026-06-01', '2026-12-09')


def test_cooldown_set_by_another_worker_mid_run_stops_requests(monkeypatch):
    import time as clock
    from jobs import refresh_corporate_actions as worker
    from tests.test_price_integrity import finmind_stub
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    calls = []
    def stub(url, params, **kw):
        calls.append(params)
        put('annual:source:finmind', {'next_attempt': clock.time() + 3600})  # another worker pauses FinMind
        return finmind_stub(url, params, **kw)
    monkeypatch.setattr(worker, 'fetch_json', Mock(side_effect=stub))
    result = worker.run(['2330.TW'], max_requests=10)
    assert len(calls) == 1 and result['stop_reason'] == 'source_cooldown'
