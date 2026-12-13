"""Per-run read sharing for whole-market documents (app.db.shared_reads)."""
from sqlalchemy import event

from app import db
from app.db import engine, get, get_many, put, put_many, put_many_leased, acquire_lease, claim, shared_reads


def _count_selects():
    seen = []
    def listener(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith('SELECT') and 'documents' in statement:
            seen.append(statement)
    event.listen(engine, 'before_cursor_execute', listener)
    return seen, lambda: event.remove(engine, 'before_cursor_execute', listener)


def test_listed_key_is_fetched_once_and_each_read_is_a_fresh_object():
    put('fundamentals:index:TW', {'2330': {'fields': {'eps': 1}}})
    seen, stop = _count_selects()
    try:
        with shared_reads(['fundamentals:index:TW']) as stats:
            first = get('fundamentals:index:TW')
            first['2330']['fields']['eps'] = 999  # a caller changing its copy
            second = get('fundamentals:index:TW', {})
            third = get_many(['fundamentals:index:TW'])['fundamentals:index:TW']
    finally:
        stop()
    assert second == third == {'2330': {'fields': {'eps': 1}}}
    assert second is not third
    assert len(seen) == 1
    assert stats == {'hits': 2, 'fetched': 1, 'fetched_bytes': len(db.json.dumps({'2330': {'fields': {'eps': 1}}}, ensure_ascii=False))}


def test_unlisted_keys_are_always_read_from_the_database():
    put('signal:state:u:2330.TW', {'grade': '買'})
    with shared_reads(['fundamentals:index:TW']) as stats:
        assert get('signal:state:u:2330.TW') == {'grade': '買'}
        put('signal:state:u:2330.TW', {'grade': '觀望'})
        assert get('signal:state:u:2330.TW') == {'grade': '觀望'}
    assert stats['fetched'] == 0 and stats['hits'] == 0


def test_missing_key_is_remembered_and_default_is_returned():
    seen, stop = _count_selects()
    try:
        with shared_reads(['corporate:catalog:X']):
            assert get('corporate:catalog:X', {}) == {}
            assert get('corporate:catalog:X') is None
            assert get_many(['corporate:catalog:X']) == {}
    finally:
        stop()
    assert len(seen) == 1


def test_get_many_mixes_cached_and_uncached_keys():
    put_many({'official:catalog:TW': {'a': 1}, 'quote:2330.TW': {'p': 1}})
    with shared_reads(['official:catalog:TW']) as stats:
        assert get('official:catalog:TW') == {'a': 1}
        put('quote:2330.TW', {'p': 2})
        assert get_many(['official:catalog:TW', 'quote:2330.TW', 'quote:none']) == {
            'official:catalog:TW': {'a': 1}, 'quote:2330.TW': {'p': 2}}
    assert stats['hits'] == 1


def test_every_write_path_drops_the_shared_copy():
    key = 'official:snapshot:TW'
    with shared_reads([key]):
        assert get(key) is None
        put(key, {'v': 1})
        assert get(key) == {'v': 1}
        put_many({key: {'v': 2}})
        assert get(key) == {'v': 2}
        owner = acquire_lease('lease:test')
        assert put_many_leased({key: {'v': 3}}, 'lease:test', owner)
        assert get(key) == {'v': 3}
    other = 'official:snapshot:TWO'
    with shared_reads([other]):
        assert get(other) is None
        assert claim(other, {'v': 1})
        assert get(other) == {'v': 1}


def test_nested_scope_reuses_the_outer_cache_and_nothing_leaks_after_exit():
    put('official:catalog:TWO', {'v': 1})
    with shared_reads(['official:catalog:TWO']) as outer:
        get('official:catalog:TWO')
        with shared_reads(['other']) as inner:
            get('official:catalog:TWO')
        assert inner is outer and outer['hits'] == 1
    # Outside the scope a change by another writer is visible immediately.
    with db.Session.begin() as session:
        session.get(db.Document, 'official:catalog:TWO').payload = '{"v": 2}'
    assert get('official:catalog:TWO') == {'v': 2}


def test_market_wide_keys_cover_documents_read_per_symbol():
    keys = set(db.market_wide_keys())
    assert {'fundamentals:index:TW', 'fundamentals:index:TWO', 'official:snapshot:TW',
            'official:snapshot:TWO', 'official:catalog:TW', 'official:catalog:TWO'} <= keys
    assert {'corporate:catalog:TaiwanStockSplitPrice', 'corporate:catalog:TaiwanStockParValueChange'} <= keys
    # Cooldown/failure markers stay live: another job may set them mid-run.
    assert not any(k.endswith(':failure') or k.startswith('annual:source:') for k in keys)
