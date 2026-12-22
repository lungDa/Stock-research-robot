"""LINE webhook acknowledges stored events fast and replies afterwards."""
import time

from fastapi.testclient import TestClient

from app.api.server import app
from app.channels import line, webhook
from app.channels import webhook_queue as queue
from app.db import documents_with_prefix, get, put
from tests.test_api import signed


def event(event_id='e1', token='tok', text='我的清單'):
    return {'type': 'message', 'webhookEventId': event_id, 'replyToken': token,
            'source': {'type': 'user', 'userId': 'Ualice'},
            'message': {'type': 'text', 'text': text}}


def test_webhook_answers_before_running_the_command(monkeypatch):
    order = []
    monkeypatch.setattr(queue, 'process', lambda ids: order.append(('process', list(ids))))
    monkeypatch.setattr(webhook, 'deliver', lambda *a, **k: order.append('deliver_inline') or True)
    body, headers = signed({'events': [event()]})
    with TestClient(app) as c:
        assert c.post('/line/webhook', content=body, headers=headers).status_code == 200
    # Only scheduled as a background task, never run inside the request.
    assert order == [('process', ['e1'])]
    assert get('line:queue:e1')['event']['replyToken'] == 'tok'


def test_end_to_end_reply_and_queue_cleanup(monkeypatch):
    calls = []
    monkeypatch.setattr(line, 'reply', lambda token, text: calls.append(token))
    body, headers = signed({'events': [event()]})
    with TestClient(app) as c:
        assert c.post('/line/webhook', content=body, headers=headers).status_code == 200
    assert calls == ['tok']
    assert documents_with_prefix('line:queue:') == {}
    assert get('event:e1')['status'] == 'done'


def test_unsupported_events_are_not_stored():
    assert queue.enqueue([{'type': 'unfollow', 'webhookEventId': 'x'}, 'junk']) == []
    assert queue.enqueue('not a list') == []
    assert documents_with_prefix('line:queue:') == {}


def test_redelivery_keeps_new_token_without_repeating_command(monkeypatch):
    commands = []
    from app.channels import commands as cmd
    monkeypatch.setattr(cmd, 'respond', lambda user, text, **kw: commands.append(text) or 'ok')
    tokens = []
    def reply(token, text):
        tokens.append(token)
        if token == 'old':
            raise RuntimeError('network')
    monkeypatch.setattr(line, 'reply', reply)
    now = time.time()
    queue.enqueue([event(token='old')], now)
    assert queue.process_one('e1', now) == 'retry'
    # A redelivery (here with a different token) refreshes the stored entry.
    queue.enqueue([event(token='new')], now + 5)
    assert get('line:queue:e1')['event']['replyToken'] == 'new'
    assert queue.process_one('e1', now + 6) == 'done'
    assert commands == ['我的清單'] and tokens == ['old', 'new']


def test_expired_event_is_dropped_without_reply(monkeypatch):
    calls = []
    monkeypatch.setattr(line, 'reply', lambda *a: calls.append(a))
    now = time.time()
    queue.enqueue([event()], now - 120)
    assert queue.process_one('e1', now) == 'expired'
    assert calls == [] and get('line:queue:e1') is None


def test_maintenance_after_ack_sends_notice_only(monkeypatch):
    calls = []
    monkeypatch.setattr(line, 'reply', lambda token, text: calls.append(text))
    monkeypatch.setattr(webhook, 'deliver', lambda *a, **k: (_ for _ in ()).throw(AssertionError('ran')))
    queue.enqueue([event()])
    put('system:maintenance', {'enabled': True})
    assert queue.process_one('e1') == 'done'
    assert calls == [webhook.MAINTENANCE]


def test_failure_notice_uses_token_so_event_is_not_retried(monkeypatch):
    def deliver(events, notified=None):
        notified.append(events[0]['webhookEventId'])
        return False
    monkeypatch.setattr(webhook, 'deliver', deliver)
    queue.enqueue([event()])
    assert queue.process_one('e1') == 'done'
    assert get('line:queue:e1') is None


def test_retries_are_bounded_and_drop_message_text(monkeypatch):
    attempts = []
    monkeypatch.setattr(webhook, 'deliver', lambda events, notified=None: attempts.append(1) or False)
    sleeps = []
    now = time.time()
    queue.enqueue([event()], now)
    ticks = iter(range(0, 100, 8))  # retries span the reply window; it is over at the end
    queue.process(['e1'], sleep=sleeps.append, clock=lambda: now + next(ticks))
    assert len(attempts) == 1 + len(queue.RETRY_DELAYS)
    assert sleeps == list(queue.RETRY_DELAYS)
    assert get('line:queue:e1') is None


def test_storage_failure_returns_503_with_notice(monkeypatch):
    notices = []
    monkeypatch.setattr(queue, 'enqueue', lambda events: (_ for _ in ()).throw(RuntimeError('db')))
    monkeypatch.setattr(line, 'reply', lambda token, text: notices.append(text))
    body, headers = signed({'events': [event()]})
    with TestClient(app) as c:
        assert c.post('/line/webhook', content=body, headers=headers).status_code == 503
    assert notices == [webhook.UNAVAILABLE]


def test_startup_answers_events_left_by_a_stopped_instance(monkeypatch):
    calls = []
    monkeypatch.setattr(line, 'reply', lambda token, text: calls.append(token))
    queue.enqueue([event('left', 'tok-left')])
    with TestClient(app):
        pass
    assert calls == ['tok-left']
    assert documents_with_prefix('line:queue:') == {}


def test_slow_worker_does_not_delete_a_newer_redelivery():
    now = time.time()
    queue.enqueue([event()], now)
    first = get('line:queue:e1')['version']
    queue.enqueue([event()], now + 3)  # redelivered while the first was in flight
    second = get('line:queue:e1')['version']
    assert first != second
    queue._discard('e1', first)
    assert get('line:queue:e1')['version'] == second
    queue._discard('e1', second)
    assert get('line:queue:e1') is None


def test_exhausted_retries_keep_a_newer_redelivery(monkeypatch):
    def deliver(events, notified=None):
        if not get('line:queue:e1').get('redelivered'):
            # LINE redelivers while this worker keeps failing.
            entry = get('line:queue:e1')
            put('line:queue:e1', {**entry, 'version': 'f' * 32, 'redelivered': True,
                                  'received_at': entry['received_at'] + 44})
        return False
    monkeypatch.setattr(webhook, 'deliver', deliver)
    now = time.time()
    queue.enqueue([event()], now)
    ticks = iter(range(0, 100, 7))
    queue.process(['e1'], sleep=lambda s: None, clock=lambda: now + next(ticks))
    assert get('line:queue:e1')['version'] == 'f' * 32


def test_stop_during_retries_ends_processing(monkeypatch):
    attempts = []
    monkeypatch.setattr(webhook, 'deliver', lambda events, notified=None: attempts.append(1) or False)
    queue.enqueue([event()])
    queue.process(['e1'], sleep=lambda s: True)
    assert attempts == [1]


def test_failed_maintenance_notice_is_retried(monkeypatch):
    monkeypatch.setattr(webhook, 'notify_unavailable', lambda events, message: False)
    queue.enqueue([event()])
    put('system:maintenance', {'enabled': True})
    assert queue.process_one('e1') == 'retry'
    assert get('line:queue:e1') is not None


def test_redelivery_past_twenty_minutes_from_original_event_expires(monkeypatch):
    calls = []
    monkeypatch.setattr(line, 'reply', lambda *a: calls.append(a))
    now = time.time()
    old = {**event(), 'timestamp': int((now - 25 * 60) * 1000)}
    queue.enqueue([old], now)
    assert queue.process_one('e1', now + 1) == 'expired'
    assert calls == []


def test_batch_is_stored_atomically(monkeypatch):
    import app.channels.webhook_queue as q
    def boom(entries):
        raise RuntimeError('db down')
    monkeypatch.setattr(q, 'put_many', boom)
    import pytest
    with pytest.raises(RuntimeError):
        q.enqueue([event('a'), event('b')])
    assert documents_with_prefix('line:queue:') == {}


def test_post_start_watch_answers_late_events_then_stops(monkeypatch):
    import threading
    calls = []
    monkeypatch.setattr(line, 'reply', lambda token, text: calls.append(token))
    class Stop:
        def __init__(self):
            self.waits = 0
        def wait(self, seconds):
            self.waits += 1
            if self.waits == 1:
                queue.enqueue([event('late', 'tok-late')])
            return False
        def is_set(self):
            return False
    queue.watch_after_start(Stop(), seconds=30, interval=10)
    assert calls == ['tok-late']
    real = threading.Event(); real.set()
    queue.watch_after_start(real, seconds=60, interval=10)  # returns at once when stopped


def test_post_start_watch_makes_one_attempt_per_pass(monkeypatch):
    attempts = []
    monkeypatch.setattr(webhook, 'deliver', lambda events, notified=None: attempts.append(1) or False)
    queue.enqueue([event()])
    class Stop:
        def wait(self, seconds):
            return False
        def is_set(self):
            return False
    queue.watch_after_start(Stop(), seconds=20, interval=10)
    assert attempts == [1, 1]


def test_maintenance_removes_stale_queue_entries():
    from jobs.maintenance import run
    now = time.time()
    queue.enqueue([event('old')], now - 7200)
    queue.enqueue([event('new')], now)
    run()
    assert get('line:queue:old') is None and get('line:queue:new') is not None
