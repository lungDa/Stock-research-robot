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
    monkeypatch.setattr(cmd, 'respond', lambda user, text: commands.append(text) or 'ok')
    tokens = []
    def reply(token, text):
        tokens.append(token)
        if token == 'old':
            raise RuntimeError('network')
    monkeypatch.setattr(line, 'reply', reply)
    now = time.time()
    queue.enqueue([event(token='old')], now)
    assert queue.process_one('e1', now) == 'retry'
    # LINE redelivers the same event with a new token.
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
    queue.enqueue([event()])
    queue.process(['e1'], sleep=sleeps.append)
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
