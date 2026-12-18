"""Fewer database round trips with the same results (BOSS list item 11)."""
import asyncio
import pytest
from sqlalchemy import event

from app.db import engine, put


def _document_selects():
    seen = []
    def listener(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith('SELECT') and 'documents' in statement:
            seen.append(params)
    event.listen(engine, 'before_cursor_execute', listener)
    return seen, lambda: event.remove(engine, 'before_cursor_execute', listener)


def _keys(seen):
    """Document keys named in captured SELECT parameters."""
    out = []
    for params in seen:
        values = params.values() if isinstance(params, dict) else params
        out += [v for v in values if isinstance(v, str)]
    return out


# --- calendar snapshot scope ---------------------------------------------

def test_scope_reads_each_calendar_key_once_and_resets_after_errors():
    from app.services import trading_calendar as tc
    put('recommendations:calendar:2026', {'year': 2026, 'closed': [], 'opened': []})
    seen, stop = _document_selects()
    try:
        with pytest.raises(RuntimeError):
            with tc.calendar_snapshot_scope():
                for _ in range(3):
                    tc.cached_read('recommendations:calendar:2026', {})
                    tc.cached_read('recommendations:session_overrides', {})  # missing: still read once
                with tc.calendar_snapshot_scope():  # nested scope shares the outer one
                    tc.cached_read('recommendations:calendar:2026', {})
                raise RuntimeError('boom')
    finally:
        stop()
    assert sorted(_keys(seen)) == ['recommendations:calendar:2026', 'recommendations:session_overrides']
    assert tc._snapshot.get() is None


def test_next_scope_sees_a_new_calendar():
    from app.services import trading_calendar as tc
    put('recommendations:calendar:2026', {'year': 2026, 'closed': [], 'opened': []})
    with tc.calendar_snapshot_scope():
        assert tc.cached_read('recommendations:calendar:2026', {})['closed'] == []
    put('recommendations:calendar:2026', {'year': 2026, 'closed': ['2026-12-25'], 'opened': []})
    with tc.calendar_snapshot_scope():
        assert tc.cached_read('recommendations:calendar:2026', {})['closed'] == ['2026-12-25']


def test_concurrent_requests_do_not_share_a_snapshot():
    from app.services import trading_calendar as tc
    seen = {}
    async def request(name):
        with tc.calendar_snapshot_scope():
            snapshot = tc._snapshot.get()
            await asyncio.sleep(0)
            await asyncio.to_thread(tc.cached_read, 'recommendations:calendar:2026', {})
            seen[name] = (snapshot, tc._snapshot.get())
    async def main():
        await asyncio.gather(request('a'), request('b'))
    asyncio.run(main())
    assert seen['a'][0] is seen['a'][1] and seen['b'][0] is seen['b'][1]
    assert seen['a'][0] is not seen['b'][0]


def test_public_quote_reads_the_calendar_once_per_request(taiwan_market, monkeypatch):
    import time
    from fastapi.testclient import TestClient
    from app.api.server import app
    from app.services.freshness import local_now
    put('quote:2330.TW', {'symbol': '2330.TW', 'name': '台積電', 'kind': 'STOCK', 'currency': 'TWD',
                          'price': 100.0, 'date': local_now().date().isoformat(), 'history': [],
                          'price_basis': '未還原收盤價', 'cached_at': time.time(), 'source': 'fixture'})
    monkeypatch.setattr('app.services.stock_identity.load_catalogs', lambda read, *a: {})
    client = TestClient(app)
    seen, stop = _document_selects()
    try:
        response = client.get('/public/quote/2330.TW')
    finally:
        stop()
    assert response.status_code == 200, response.text
    calendar = [k for k in _keys(seen) if k.startswith('recommendations:')]
    assert len(calendar) == len(set(calendar)), calendar


# --- batch jobs ----------------------------------------------------------

def test_watched_symbols_matches_per_user_watches_with_two_queries():
    from app.services.watchlist import add, watches, watched_symbols
    add('Ualice', '2330'); add('Ualice', '2412'); add('Ubob', '2330'); add('Ucarol', '0050')
    users = ['Ubob', 'Ualice', 'Unobody', 'Ucarol']
    expected = [s for u in users for s in watches(u)]
    seen = []
    def listener(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith('SELECT'):
            seen.append(statement)
    event.listen(engine, 'before_cursor_execute', listener)
    try:
        assert watched_symbols(users) == expected
    finally:
        event.remove(engine, 'before_cursor_execute', listener)
    assert sum('watchlist' in s for s in seen) == 1
    assert watched_symbols([]) == []


def test_nudge_reads_signal_states_in_one_batch(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import time as time_module
    from app.services import proactive, assistant
    from app.services.watchlist import add
    from jobs.notify import slot
    local = datetime(2026, 11, 6, 18, 30, tzinfo=ZoneInfo('Asia/Taipei'))
    for code in ('2330', '2412', '2308', '2317'):
        add('Ualice', code)
    put('signal:state:Ualice:2317.TW', {'sent_at': local.timestamp() - 60})
    monkeypatch.setattr(proactive.time, 'time', lambda: local.timestamp())
    calls = []
    seen, stop = _document_selects()
    try:
        proactive.nudge('Ualice', local.date().isoformat(), local.timestamp(), 100, 3, slot,
                        lambda *a: calls.append(a), time_module.monotonic() + 40, local)
    finally:
        stop()
    assert not calls  # a signal was already sent today: no extra brief
    signal_selects = [p for p in seen if any(str(k).startswith('signal:state:') for k in _keys([p]))]
    assert len(signal_selects) == 1


def test_document_keys_with_prefix_matches_documents_with_prefix():
    from app.db import document_keys_with_prefix, documents_with_prefix
    for key in ('line:queue:b', 'line:queue:a', 'line:queue_x', 'line:queue:c', 'other'):
        put(key, {'v': key})
    assert document_keys_with_prefix('line:queue:', 2) == list(documents_with_prefix('line:queue:', 2)) == \
        ['line:queue:a', 'line:queue:b']
    assert document_keys_with_prefix('line:queue_', 10) == ['line:queue_x']  # "_" is not a wildcard


def test_watched_symbols_keeps_canonical_merges_and_batches_large_user_lists(monkeypatch):
    from app.db import Session, Watch
    from app.services import watchlist
    monkeypatch.setattr(watchlist, 'load_catalogs', lambda read, *a: {'TW': {'2330': {}}, 'TWO': {'6488': {}}})
    with Session.begin() as s:
        # Legacy rows: wrong market suffixes that canonicalise to one symbol.
        for user, symbol in [('Ualice', '6488.TW'), ('Ualice', '6488.TWO'), ('Ualice', '2330.TWO'),
                             ('U0500', '2330.TW')]:
            s.add(Watch(user=user, symbol=symbol))
    users = [f'U{i:04d}' for i in range(501)] + ['Ualice', 'Ualice']
    expected = [s for u in users for s in watchlist.watches(u)]
    statements = []
    listener = lambda conn, cursor, statement, *rest: statements.append(statement)
    event.listen(engine, 'before_cursor_execute', listener)
    try:
        assert watchlist.watched_symbols(users) == expected
    finally:
        event.remove(engine, 'before_cursor_execute', listener)
    assert sum('watchlist' in s for s in statements) == 2  # 503 users -> batches of 500 + 3
    assert expected.count('6488.TWO') == 2 and '2330.TWO' not in expected
