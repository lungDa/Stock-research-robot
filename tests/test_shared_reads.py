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
    put('fundamentals:index:TW', {'2330': {'name': '台積電', 'fields': {'eps': 1}}})
    seen, stop = _count_selects()
    try:
        with shared_reads(['fundamentals:index:TW']) as stats:
            first = get('fundamentals:index:TW')
            first['2330']['fields']['eps'] = 999  # a caller changing its copy
            second = get('fundamentals:index:TW', {})
            third = get_many(['fundamentals:index:TW'])['fundamentals:index:TW']
    finally:
        stop()
    assert second == third == {'2330': {'name': '台積電', 'fields': {'eps': 1}}}
    assert second is not third
    assert len(seen) == 1
    timing = {k: stats.pop(k) for k in ('db_read_calls', 'db_read_ms')}
    assert stats == {'hits': 2, 'fetched': 1, 'fetched_bytes': len(db.json.dumps({'2330': {'name': '台積電', 'fields': {'eps': 1}}}, ensure_ascii=False).encode())}
    assert timing['db_read_calls'] == 1 and type(timing['db_read_ms']) is int and timing['db_read_ms'] >= 0


def test_unlisted_keys_are_always_read_from_the_database():
    put('signal:state:u:2330.TW', {'grade': '買'})
    with shared_reads(['fundamentals:index:TW']) as stats:
        assert get('signal:state:u:2330.TW') == {'grade': '買'}
        put('signal:state:u:2330.TW', {'grade': '觀望'})
        assert get('signal:state:u:2330.TW') == {'grade': '觀望'}
    assert stats['fetched'] == 0 and stats['hits'] == 0


def test_missing_key_is_read_again_so_another_jobs_write_is_seen():
    with shared_reads(['corporate:catalog:X']) as stats:
        assert get('corporate:catalog:X', {}) == {}
        assert get_many(['corporate:catalog:X']) == {}
        _write_elsewhere('corporate:catalog:X', {'status': 'ok'})
        assert get('corporate:catalog:X') == {'status': 'ok'}
        assert get_many(['corporate:catalog:X']) == {'corporate:catalog:X': {'status': 'ok'}}
    assert stats['fetched'] == 1 and stats['hits'] == 1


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
        put(key, {'v': 0})
        assert get(key) == {'v': 0}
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


def _write_elsewhere(key, value):
    """Another job's write: straight to the database, not through this run."""
    with db.Session.begin() as session:
        row = session.get(db.Document, key)
        if row is None:
            session.add(db.Document(key=key, payload=db.json.dumps(value)))
        else:
            row.payload = db.json.dumps(value)


def test_official_cache_sees_a_snapshot_another_job_wrote_after_a_failure():
    import time
    import pytest
    from app.providers import taiwan_official
    key = 'official:catalog:TW'
    def failing():
        raise ValueError('source down')
    with shared_reads([key]):
        with pytest.raises(ValueError):
            taiwan_official.cached('catalog:TW', 3600, failing)
        _write_elsewhere(key, {'at': time.time(), 'data': {'2330': 'x'}})
        # Without a re-check this would hit the 300 s failure cooldown.
        assert taiwan_official.cached('catalog:TW', 3600, failing) == {'2330': 'x'}


def test_official_cache_re_reads_an_expired_shared_copy_before_downloading():
    import time
    from app.providers import taiwan_official
    key = 'official:catalog:TWO'
    put(key, {'at': time.time() - 7200, 'data': {'old': 1}})
    calls = []
    def loader():
        calls.append(1)
        return {'new': 1}
    with shared_reads([key]):
        assert get(key)['data'] == {'old': 1}
        _write_elsewhere(key, {'at': time.time(), 'data': {'fresh': 1}})
        assert taiwan_official.cached('catalog:TWO', 3600, loader) == {'fresh': 1}
    assert not calls


def test_scope_is_cleared_when_the_job_raises():
    import pytest
    put('official:catalog:TW', {'v': 1})
    with pytest.raises(RuntimeError):
        with shared_reads(['official:catalog:TW']):
            get('official:catalog:TW')
            raise RuntimeError('job failed')
    assert db._shared_reads.get() is None
    _write_elsewhere('official:catalog:TW', {'v': 2})
    assert get('official:catalog:TW') == {'v': 2}


def test_quote_and_rating_are_unchanged_and_need_far_fewer_reads(taiwan_market, verified_actions):
    """Same synthetic market with and without sharing: identical results."""
    import time
    from datetime import timedelta
    from app.providers.corporate_actions import CATALOG_FEEDS, catalog_key
    from app.services.freshness import local_now
    from app.services.research import cached_quote
    from app.services.multifactor import rated
    from app.services.trading_calendar import calendar_snapshot
    today = local_now().date()
    rows, d = [], today - timedelta(days=120)
    while d <= today:
        if d.weekday() < 5:
            rows.append({'date': d.isoformat(), 'close': 100.0, 'open': 100, 'high': 101, 'low': 99, 'volume': 1000})
        d += timedelta(days=1)
    meta = {'source': 'https://openapi.twse.com.tw/', 'as_of': today.isoformat(), 'fetched_at': time.time()}
    put('fundamentals:index:TW', {str(1000 + i): {'name': '測試', 'fields': {
        'kind': {**meta, 'value': 'STOCK'}, 'pe': {**meta, 'value': 15},
        'eps': {**meta, 'value': 1.2, 'period': '2026Q3'}}} for i in range(300)})
    catalog = {'status': 'ok', 'catalog_contract': 'shared_catalog_v2', 'invalid': [], 'coverage_windows': [],
               'events': {str(1000 + i): [] for i in range(0, 300, 7)}}
    for feed in CATALOG_FEEDS:
        put(catalog_key(feed), catalog)
    symbols = [f'{1001 + i}.TW' for i in range(5)]
    for symbol in symbols:
        verified_actions(symbol, rows[0]['date'], rows[-1]['date'])
    for symbol in symbols:
        put('quote:' + symbol, {'symbol': symbol, 'name': 'x', 'price': 100.0, 'date': rows[-1]['date'],
                                'currency': 'TWD', 'cached_at': time.time(), 'history': rows,
                                'price_basis': '未還原收盤價', 'updated_at': 'x'})

    def work():
        return [rated(cached_quote(s), 'Ualice') for s in symbols]

    def comparable(items):
        return [{k: v for k, v in item.items() if k != 'cached_age_seconds'} for item in items]

    seen, stop = _count_selects()
    try:
        plain = work()
        plain_reads = len(seen)
        seen.clear()

        @calendar_snapshot
        def shared():
            with shared_reads(db.market_wide_keys()):
                return work()
        sharing = shared()
        shared_reads_count = len(seen)
    finally:
        stop()
    assert comparable(sharing) == comparable(plain)
    assert all(item['adjustment_status'] == 'verified' for item in sharing)
    # Plain reads already share the calendar within each call, so the job-wide
    # sharing saves about a third more (85 -> 45 on this fixture).
    assert shared_reads_count * 3 < plain_reads * 2


def test_catalog_reader_sees_a_catalog_written_during_the_run():
    import time
    from app.providers import taiwan_official
    with shared_reads(db.market_wide_keys()):
        assert taiwan_official.catalog('TW') == {}
        _write_elsewhere('official:catalog:TW', {'at': time.time(), 'data': {'2330': {'name': '台積電'}}})
        assert taiwan_official.catalog('TW') == {'2330': {'name': '台積電'}}


def test_snapshot_needing_evening_refresh_re_checks_the_database_first(monkeypatch):
    import time
    from app.providers import taiwan_official
    stale_at = time.time() - 600
    monkeypatch.setattr(taiwan_official, 'needs_evening_refresh', lambda at, day: at <= stale_at)
    put('official:snapshot:TW', {'at': stale_at, 'data': {'2330': {'date': '2026-12-10', 'close': 1}}})
    calls = []
    def loader():
        calls.append(1)
        return {'2330': {'date': '2026-12-11', 'close': 9}}
    with shared_reads(db.market_wide_keys()):
        assert get('official:snapshot:TW')['at'] == stale_at
        _write_elsewhere('official:snapshot:TW', {'at': time.time(), 'data': {'2330': {'date': '2026-12-11', 'close': 2}}})
        assert taiwan_official.cached('snapshot:TW', 3600, loader)['2330']['close'] == 2
        # Same refresh rule still downloads when nobody else has refreshed.
        _write_elsewhere('official:snapshot:TW', {'at': stale_at, 'data': {'2330': {'date': '2026-12-10', 'close': 1}}})
        db.forget_shared(['official:snapshot:TW'])
        assert taiwan_official.cached('snapshot:TW', 3600, loader)['2330']['close'] == 9
    assert calls == [1]


def test_cached_quote_reads_calendar_once_and_batches_quote_documents(taiwan_market):
    """One LINE quote lookup: the calendar is read once, the quote and its
    Taiwan backups in one statement (23 document SELECTs before, 7 now)."""
    import time
    from app.services.research import cached_quote
    from app.services.freshness import local_now
    day = local_now().date().isoformat()
    put('quote:2330.TW', {'symbol': '2330.TW', 'name': '台積電', 'kind': 'STOCK', 'currency': 'TWD',
                          'price': 100.0, 'date': day, 'history': [], 'price_basis': '未還原收盤價',
                          'cached_at': time.time(), 'source': 'fixture'})
    seen, stop = _count_selects()
    try:
        quote = cached_quote('2330.TW')
    finally:
        stop()
    assert quote['symbol'] == '2330.TW' and quote['price'] == 100.0
    # In the first days of January the last close is in the old year: one more calendar document.
    from app.services.trading_calendar import cached_read, expected_close
    last_close = expected_close(local_now(), cached_read)
    extra = int(last_close is not None and last_close.year != local_now().year)
    assert len(seen) <= 7 + extra, len(seen)
