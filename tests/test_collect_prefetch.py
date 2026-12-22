"""The full-market Top 10 pass reads ~300 batches; reads overlap (COLLECT_READERS) but results
come back in order, the deadline still stops the pass, and at most COLLECT_READERS are in flight."""
import threading
import time

import pytest

from app.services import market_recommendations as mr


def test_prefetch_keeps_order_and_overlaps_reads(monkeypatch):
    live, peak, lock = [0], [0], threading.Lock()

    def slow_get_many(keys):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.05)
        with lock:
            live[0] -= 1
        return {k: {'v': k} for k in keys}
    monkeypatch.setattr(mr, 'get_many', slow_get_many)
    batches = [[f's{i}'] for i in range(12)]
    started = time.monotonic()
    out = list(mr._prefetched(batches, lambda b: ['k:' + b[0]], time.monotonic() + 30))
    assert [b for b, _ in out] == batches and out[3][1] == {'k:s3': {'v': 'k:s3'}}
    assert peak[0] <= mr.COLLECT_READERS and peak[0] > 1
    assert time.monotonic() - started < 12 * 0.05 * 0.8   # Faster than one read at a time.


def test_prefetch_deadline_stops_the_pass(monkeypatch):
    monkeypatch.setattr(mr, 'get_many', lambda keys: {})
    with pytest.raises(TimeoutError):
        list(mr._prefetched([['a'], ['b']], lambda b: b, time.monotonic() - 1))


def test_prefetch_read_error_propagates(monkeypatch):
    def broken(keys):
        raise RuntimeError('db down')
    monkeypatch.setattr(mr, 'get_many', broken)
    with pytest.raises(RuntimeError):
        list(mr._prefetched([['a']], lambda b: b, time.monotonic() + 30))
    assert list(mr._prefetched([], lambda b: b, time.monotonic() + 30)) == []
