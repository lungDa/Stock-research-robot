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


def test_database_error_in_batch_is_not_retried_per_symbol(monkeypatch):
    from sqlalchemy.exc import OperationalError
    _scenario(monkeypatch, 3)
    def down(items, user, config=None):
        raise OperationalError('select', {}, Exception('db down'))
    monkeypatch.setattr(notify, 'rated_many', down)
    monkeypatch.setattr(notify, 'rated', lambda *a: pytest.fail('must not retry per symbol'))
    with pytest.raises(OperationalError):
        notify.run()
