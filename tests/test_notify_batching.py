"""Digest rating in blocks: same pushes and states as symbol-by-symbol, fewer reads."""
import time
import types

import pytest

from app.db import get, put
from app.services.watchlist import add, toggle
from jobs import notify

SYMBOLS = ['2330', '2317', '2454', '2412', '2882', '1301', '2002']


def _quote(symbol, stale=False):
    day = notify.local_now().date().isoformat()
    return dict(symbol=symbol, name='測試', price=100, currency='TWD', date=day,
                cached_at=time.time() - (40 * 3600 if stale else 0))


GRADES = {'2330.TW': '買', '2317.TW': '觀望', '2454.TW': '資料不足', '2412.TW': '強力買',
          '2882.TW': '買', '1301.TW': '買', '2002.TW': '觀望'}


def _scenario(monkeypatch, chunk, rated_calls=None):
    """Seven symbols covering pending retry, legacy data-gap pending, stale
    quote, data gap, upgrade, unchanged and a first buy signal."""
    monkeypatch.setattr(notify, 'CHUNK', chunk)
    toggle('Ualice', True)
    for code in SYMBOLS:
        add('Ualice', code)
    now = time.time()
    day = notify.local_now().date().isoformat()
    revision = notify.config_hash(notify.settings_for('Ualice'))
    put('signal:state:Ualice:2317.TW', {'grade': '觀望', 'config_hash': revision, 'pending': {
        'day': day, 'created_at': now - 600, 'retry_key': 'k-2317', 'grade': '買', 'config_hash': revision,
        'text': 'retry 2317', 'last_attempt': now - 120}})
    put('signal:state:Ualice:2882.TW', {'grade': '觀望', 'config_hash': revision, 'pending': {
        'day': day, 'created_at': now - 600, 'retry_key': 'k-gap', 'grade': '資料不足', 'config_hash': revision,
        'text': 'old gap', 'last_attempt': now - 120}})
    put('signal:state:Ualice:2412.TW', {'grade': '買', 'config_hash': revision})
    put('signal:state:Ualice:2002.TW', {'grade': '觀望', 'config_hash': revision})
    monkeypatch.setattr(notify, 'quota', lambda: 100)
    monkeypatch.setattr(notify, 'cached_quote', lambda s: _quote(s, stale=s == '1301.TW'))
    def batch(items, user, config=None):
        if rated_calls is not None:
            rated_calls.append((len(items), config))
        return [{**d, 'rating': {'grade': GRADES[d['symbol']], 'score': 70, 'coverage': 100, 'checks': []}}
                for d in items]
    monkeypatch.setattr(notify, 'rated_many', batch)
    pushes = []
    monkeypatch.setattr(notify, 'push', lambda user, text, key: pushes.append((user, text, key)) or {'ok': True})
    # These tests compare batching, not layout: keep the plain-text form (cards are covered in test_line_cards).
    monkeypatch.setattr(notify, 'payload', notify.message)
    return pushes


def _final_states():
    out = {}
    for code in SYMBOLS:
        state = get('signal:state:Ualice:' + code + '.TW')
        if state:
            state = {k: v for k, v in state.items() if k not in ('sent_at',)}
            if 'pending' in state:
                state['pending'] = {k: v for k, v in state['pending'].items() if k not in ('retry_key', 'last_attempt', 'created_at')}
        out[code] = state
    return out


def _texts(pushes):
    return [(user, text) for user, text, _ in pushes]


@pytest.mark.parametrize('chunk', [2, 3, 5])
def test_block_rating_gives_the_same_pushes_and_states_as_one_by_one(monkeypatch, chunk):
    one = _scenario(monkeypatch, 1)
    notify.run()
    expected_pushes, expected_states = _texts(one), _final_states()
    from app.db import Base, engine, init_db
    Base.metadata.drop_all(engine); init_db()
    calls = []
    block = _scenario(monkeypatch, chunk, calls)
    notify.run()
    assert _texts(block) == expected_pushes
    assert _final_states() == expected_states
    # The pending retry keeps its key; the legacy data-gap pending was retired.
    assert ('Ualice', 'retry 2317') in expected_pushes
    assert 'pending' not in (expected_states['2882'] or {})
    assert expected_states['1301'] is None  # stale quote: untouched
    # Only fresh quotes without a pending message are rated, at most `chunk` per read.
    assert sum(size for size, _ in calls) == 5 and all(size <= chunk for size, _ in calls)
    assert len(calls) < 5


def test_rating_uses_the_same_strategy_copy_that_is_hashed(monkeypatch):
    calls = []
    _scenario(monkeypatch, 3, calls)
    put('strategy:Ualice', {**notify.settings_for('Ualice'), 'daily_cap': 2})
    notify.run()
    assert calls and all(config == notify.settings_for('Ualice') for _, config in calls)


def test_budget_stop_points_the_cursor_at_the_first_symbol_not_acted_on(monkeypatch, capsys):
    pushes = _scenario(monkeypatch, 3)
    clock = types.SimpleNamespace(now=0.0)
    fake_time = types.SimpleNamespace(monotonic=lambda: clock.now, time=time.time)
    monkeypatch.setattr(notify, 'time', fake_time)
    def slow_quote(symbol):
        clock.now += 30
        return _quote(symbol)
    monkeypatch.setattr(notify, 'cached_quote', slow_quote)
    order = notify.watches('Ualice')
    assert order[:5] == ['1301.TW', '2002.TW', '2317.TW', '2330.TW', '2412.TW']
    notify.run()
    # Block 1: 1301 (t=30), 2002 (t=60), 2317 (pending, no quote) all acted on.
    # Block 2 starts at t=60: 2330 quoted (t=90); 2412 would start past
    # deadline-20 (75 s), so the block shrinks to 2330 and the run stops there.
    assert get('signal:cursor:Ualice')['next_symbol'] == '2412.TW'
    assert [text.split('（')[1][:4] for _, text in _texts(pushes) if text.startswith('股海')] == ['1301', '2330']
    assert 'budget_exhausted' in capsys.readouterr().out
    # The next run starts at the cursor and finishes the rest.
    clock.now = 0.0
    monkeypatch.setattr(notify, 'cached_quote', lambda s: _quote(s, stale=s == '1301.TW'))
    notify.run()
    assert get('signal:cursor:Ualice')['next_symbol'] is None
    assert ('Ualice', 'retry 2317') in _texts(pushes)


def test_failed_batch_falls_back_to_rating_each_symbol(monkeypatch):
    pushes = _scenario(monkeypatch, 3)
    def broken(items, user, config=None):
        raise ValueError('one bad document')
    monkeypatch.setattr(notify, 'rated_many', broken)
    single = []
    def one(d, user, config):
        single.append(d['symbol'])
        return {**d, 'rating': {'grade': GRADES[d['symbol']], 'score': 70, 'coverage': 100, 'checks': []}}
    monkeypatch.setattr(notify, 'rated', one)
    notify.run()
    assert '2330.TW' in single and pushes


@pytest.mark.parametrize('error', ['operational', 'pool_timeout', 'deadline'])
def test_database_error_in_batch_is_not_retried_per_symbol(monkeypatch, error):
    from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout
    from app.db import DeadlineExceeded
    exc = {'operational': OperationalError('select', {}, Exception('db down')),
           'pool_timeout': PoolTimeout('pool exhausted'), 'deadline': DeadlineExceeded('late')}[error]
    _scenario(monkeypatch, 3)
    def down(items, user, config=None):
        raise exc
    monkeypatch.setattr(notify, 'rated_many', down)
    monkeypatch.setattr(notify, 'rated', lambda *a: pytest.fail('must not retry per symbol'))
    with pytest.raises(type(exc)):
        notify.run()


def test_quote_error_fails_after_the_earlier_symbols_are_acted_on(monkeypatch):
    pushes = _scenario(monkeypatch, 7)  # one block: the error is inside it
    order = notify.watches('Ualice')  # 1301, 2002, 2317 (pending retry), 2330, ...
    def quote(symbol):
        if symbol == '2330.TW':
            raise RuntimeError('quote source broke')
        return _quote(symbol)
    monkeypatch.setattr(notify, 'cached_quote', quote)
    put('signal:state:Ualice:2330.TW', {})
    with pytest.raises(RuntimeError, match='quote source broke'):
        notify.run()
    # 2317's retry (before 2330 in the list) still went out, as one by one did.
    assert ('Ualice', 'retry 2317') in _texts(pushes)
    assert order.index('2317.TW') < order.index('2330.TW')


def test_second_fallback_rating_error_keeps_the_first_push_saved(monkeypatch):
    pushes = _scenario(monkeypatch, 7)  # one block: both ratings fall back inside it
    monkeypatch.setattr(notify, 'rated_many', lambda *a, **k: (_ for _ in ()).throw(ValueError('batch')))
    seen = []
    def one(d, user, config):
        seen.append(d['symbol'])
        if len(seen) == 2:
            raise ValueError('second symbol bad')
        return {**d, 'rating': {'grade': '買', 'score': 70, 'coverage': 100, 'checks': []}}
    monkeypatch.setattr(notify, 'rated', one)
    with pytest.raises(ValueError, match='second symbol bad'):
        notify.run()
    first = seen[0][:4]
    assert [t for _, t in _texts(pushes) if t.startswith('股海')][0].split('（')[1][:4] == first
    assert get('signal:state:Ualice:' + seen[0])['grade'] == '買'
    assert 'sent_at' in get('signal:state:Ualice:' + seen[0])
    later = [s for s in notify.watches('Ualice') if s not in seen and s != '2317.TW']
    assert all(not get('signal:state:Ualice:' + s) or 'sent_at' not in get('signal:state:Ualice:' + s) for s in later)


def test_quota_running_low_inside_a_block_stops_before_the_next_push(monkeypatch):
    pushes = _scenario(monkeypatch, 3)
    monkeypatch.setattr(notify, 'quota', lambda: 7)  # two pushes allowed (stop at <=5)
    before = {s: get('signal:state:Ualice:' + s) for s in notify.watches('Ualice')}
    notify.run()
    # 2317 retry (6 left), 2330 first buy (5 left); 2412's upgrade then stops
    # the run before taking a slot or writing a pending message.
    assert [t.split('（')[1][:4] if t.startswith('股海') else t for _, t in _texts(pushes)] == ['retry 2317', '2330']
    day = notify.local_now().date().isoformat()
    assert [k for k in range(5) if get(f'signal:slot:{day}:Ualice:{k}')] == [0]
    assert get('signal:state:Ualice:2412.TW') == before['2412.TW']


def test_rated_many_rates_with_the_strategy_it_is_given(monkeypatch):
    from app.services import multifactor
    put('strategy:Ualice', {**multifactor.DEFAULT, 'daily_cap': 1})
    pinned = {**multifactor.DEFAULT, 'daily_cap': 9}
    used = []
    monkeypatch.setattr(multifactor, 'rated', lambda d, user, config, documents: used.append(config) or d)
    multifactor.rated_many([{'symbol': '2330.TW'}], 'Ualice', pinned)
    multifactor.rated_many([{'symbol': '2330.TW'}], 'Ualice')
    assert used[0] is pinned and used[1]['daily_cap'] == 1


def test_acting_past_the_full_budget_stops_with_the_cursor_on_the_next_symbol(monkeypatch, capsys):
    pushes = _scenario(monkeypatch, 7)
    clock = types.SimpleNamespace(now=0.0)
    monkeypatch.setattr(notify, 'time', types.SimpleNamespace(monotonic=lambda: clock.now, time=time.time))
    def slow_push(user, text, key):
        clock.now += 100  # first push alone exceeds the 95 s budget
        pushes.append((user, text, key))
    monkeypatch.setattr(notify, 'push', slow_push)
    notify.run()
    order = notify.watches('Ualice')
    # 1301 stale, 2002 unchanged, 2317 retry pushed (t=100 > 95): stop at 2330.
    assert _texts(pushes) == [('Ualice', 'retry 2317')]
    assert get('signal:cursor:Ualice')['next_symbol'] == order[order.index('2317.TW') + 1] == '2330.TW'
    assert 'budget_exhausted' in capsys.readouterr().out


def test_a_slow_first_symbol_still_moves_the_cursor(monkeypatch):
    _scenario(monkeypatch, 3)
    clock = types.SimpleNamespace(now=0.0)
    monkeypatch.setattr(notify, 'time', types.SimpleNamespace(monotonic=lambda: clock.now, time=time.time))
    def very_slow(symbol):
        clock.now += 200
        return _quote(symbol)
    monkeypatch.setattr(notify, 'cached_quote', very_slow)
    notify.run()
    assert get('signal:cursor:Ualice')['next_symbol'] == notify.watches('Ualice')[1]
