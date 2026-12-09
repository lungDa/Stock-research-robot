"""LINE wording for 資料不足, data-gap notifications, and shared event catalogs. Synthetic data only."""
from unittest.mock import Mock
import pytest
from app.db import get, put
from app.services.grade_text import gap_note, grade_text


def row(grade, checks, states=None, market_usable=True):
    return {'rating': {'grade': grade, 'checks': checks, 'market_usable': market_usable},
            'data_quality': {'rule_fields': [{'metric': m, 'state': s} for m, s in (states or {}).items()]}}


def check(metric, passed):
    return {'metric': metric, 'label': metric, 'passed': passed}


def test_grade_text_names_pending_and_unsourced_items():
    r = row('資料不足', [check('eps_latest', True), check('price_ma20', None), check('ma20_ma60', None),
                        check('expense_pct', None)],
            {'price_ma20': 'adjustment_missing', 'ma20_ma60': 'adjustment_missing', 'expense_pct': 'unsupported'})
    assert grade_text(r) == '資料不足（待補 還原均線；無來源 ETF費用率）'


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
    monkeypatch.setattr(notify, 'rated', lambda d, u: {**d, 'rating': {'grade': '資料不足', 'score': None, 'coverage': 50, 'checks': []}})
    notify.run()
    assert not calls and get(key)['grade'] == '觀望'
    # When data returns with the same grade, nothing is pushed either.
    monkeypatch.setattr(notify, 'rated', lambda d, u: {**d, 'rating': {'grade': '觀望', 'score': 50, 'coverage': 100, 'checks': []}})
    notify.run()
    assert not calls


def test_legacy_gap_baseline_is_replaced_without_push(monkeypatch):
    from tests.test_jobs import setup_signals
    from app.services.multifactor import DEFAULT, config_hash
    notify = setup_signals(monkeypatch); calls = []
    monkeypatch.setattr(notify, 'push', lambda *a: calls.append(a))
    key = 'signal:state:Ualice:2330.TW'
    put(key, {'grade': '資料不足', 'config_hash': config_hash(DEFAULT)})
    monkeypatch.setattr(notify, 'rated', lambda d, u: {**d, 'rating': {'grade': '觀望', 'score': 50, 'coverage': 100, 'checks': []}})
    notify.run()
    assert not calls and get(key)['grade'] == '觀望'
    # A later upgrade is reported against the real baseline.
    monkeypatch.setattr(notify, 'rated', lambda d, u: {**d, 'rating': {'grade': '買', 'score': 70, 'coverage': 100, 'checks': []}})
    notify.run()
    assert len(calls) == 1 and '觀望 → 買' in calls[0][1]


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
    from app.providers.corporate_actions import feed_state, catalog_key
    docs = {catalog_key('TaiwanStockSplitPrice'): {'status': 'ok', 'coverage_windows': [{'start': 'a', 'end': 'b'}],
            'events': {'2330': [{'date': 'x'}]}, 'invalid': ['2317']}}
    read = lambda k, d=None: docs.get(k, d)
    assert feed_state(read, '2330.TW', 'TaiwanStockSplitPrice')['events'] == [{'date': 'x'}]
    assert feed_state(read, '1101.TW', 'TaiwanStockSplitPrice')['events'] == []
    assert feed_state(read, '2317.TW', 'TaiwanStockSplitPrice')['status'] == 'invalid'
    assert feed_state(read, '2330.TW', 'TaiwanStockParValueChange') == {}


def test_worker_fetches_catalogs_once_for_many_symbols_and_skips_fresh(monkeypatch):
    from jobs import refresh_corporate_actions as worker
    from app.providers.corporate_actions import CATALOG_FEEDS
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    loader = Mock(return_value={'status': 200, 'data': []})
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
    monkeypatch.setattr(worker, 'fetch_json', Mock(return_value={'status': 200, 'data': []}))
    result = worker.run(['2330.TW', '2317.TW'], max_requests=3)
    assert result['action_requests'] == 3 and result['stop_reason'] == 'request_limit'
    assert result['pending_feeds'] == 3


def test_worker_stops_on_source_rejection(monkeypatch):
    from jobs import refresh_corporate_actions as worker
    from app.providers.finmind_batch import SourceRejected
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    loader = Mock(return_value={'status': 402, 'data': []})
    monkeypatch.setattr(worker, 'fetch_json', loader)
    result = worker.run(['2330.TW'], max_requests=10)
    assert result['failed_feeds'] >= 1
