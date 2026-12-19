"""In-memory stand-ins for the ranking worker's lease and atomic writes."""
import copy
from contextlib import contextmanager


def install(monkeypatch, module, store, *, lease_ok=True):
    """Route module.get/put/claim and the worker lease helpers to ``store``."""
    state = {'renew': lease_ok}

    @contextmanager
    def owned_lease(*a, **k):
        yield 'test-owner'

    def claim(key, value):
        if key in store:
            return False
        store[key] = copy.deepcopy(value)  # Like a database row: later in-place edits are not saved.
        return True

    def put_many_leased(documents, key, owner, seconds=180):
        if not state['renew']:
            return False
        store.update(copy.deepcopy(documents))
        return True

    monkeypatch.setattr(module, 'get', lambda key, default=None: store.get(key, default))
    monkeypatch.setattr(module, 'put', store.__setitem__)
    monkeypatch.setattr(module, 'claim', claim)
    monkeypatch.setattr(module, 'owned_lease', owned_lease)
    monkeypatch.setattr(module, 'renew_lease', lambda *a, **k: state['renew'])
    monkeypatch.setattr(module, 'put_many_leased', put_many_leased)
    return state
