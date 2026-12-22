"""Item 14: a ranking push is neither lost nor sent twice when a run dies half way.

LINE de-duplicates a push by its X-Line-Retry-Key for 24 hours and answers 409 with the
accepted request id when the same key comes back. The outbox stores one retry key per
entry, so every path below must resend an unconfirmed entry with its ORIGINAL key and never
send a confirmed entry again."""
import time

import pytest

from app.db import get, put
from jobs import recommend
from jobs.recommend import RankingBlocked, deliver

KEY = 'recommendations:outbox:2026-12-23:evening:fixture'


class Line:
    """LINE as seen through push(): the first push of a key is accepted (200), a repeat of an
    accepted key answers 409 with the original request id, exactly as app.channels.line.send."""
    def __init__(self):
        self.accepted = {}      # retry key -> text delivered to the phone (once per key)
        self.calls = []

    def push(self, user, text, key):
        self.calls.append(key)
        if key in self.accepted:
            return {'http_status': 409, 'accepted_request_id': 'req-' + key,
                    'delivery_status': 'api_accepted_only'}
        self.accepted[key] = text
        return {'http_status': 200, 'request_id': 'req-' + key, 'delivery_status': 'api_accepted_only'}


@pytest.fixture
def line(monkeypatch):
    fake = Line()
    monkeypatch.setattr(recommend, 'push', fake.push)
    return fake


def failing_save_after(n):
    """A save_state that works n times, then fails like a lost lease or a dropped DB connection."""
    done = []
    def save(key, state):
        if len(done) >= n:
            raise RuntimeError('database write failed')
        done.append(key)
        put(key, state)
    return save


def test_accepted_push_whose_save_failed_is_resent_with_the_same_key_and_delivered_once(line):
    with pytest.raises(RuntimeError):
        deliver('fixture', KEY, ['part-1', 'part-2'], False, 100, save_state=failing_save_after(0))
    stored = get(KEY)
    assert [m['sent'] for m in stored['messages']] == [False, False]   # Acceptance never saved.
    first_key = stored['messages'][0]['retry_key']
    deliver('fixture', KEY, [], False, 100)                               # The next run resends.
    assert line.calls[:2] == [first_key, first_key]                       # Same key, not a new one.
    assert len(line.accepted) == 2                                        # Each entry reached LINE once.
    after = get(KEY)['messages']
    assert all(m['sent'] for m in after)
    assert after[0]['acceptance']['http_status'] == 409                  # Confirmed by LINE's 409.


def test_partly_sent_outbox_resends_only_the_unconfirmed_entries(line):
    with pytest.raises(RuntimeError):
        deliver('fixture', KEY, ['a', 'b', 'c'], False, 100, save_state=failing_save_after(1))
    keys = [m['retry_key'] for m in get(KEY)['messages']]
    assert [m['sent'] for m in get(KEY)['messages']] == [True, False, False]
    deliver('fixture', KEY, [], False, 100)
    assert line.calls == [keys[0], keys[1], keys[1], keys[2]]           # Entry 0 never again.
    assert set(line.accepted) == set(keys)


def test_a_later_run_with_new_texts_still_sends_the_stored_entries(line):
    """A rebuilt report must not replace what may already be on the phone."""
    deliver('fixture', KEY, ['old-1'], False, 100, save_state=lambda k, s: None)  # Accepted, not saved.
    deliver('fixture', KEY, ['rebuilt-1'], False, 100)
    assert list(line.accepted.values()) == ['old-1']


def test_expired_outbox_is_never_resent(line):
    put(KEY, {'created_at': time.time() - 23 * 3600 - 1,
              'messages': [{'text': 'x', 'retry_key': 'k', 'sent': False}]})
    with pytest.raises(RankingBlocked) as exc:
        deliver('fixture', KEY, [], False, 100)
    assert exc.value.reason == 'outbox_expired' and line.calls == []


def test_two_workers_creating_the_outbox_send_under_one_set_of_keys(line, monkeypatch):
    real_claim = recommend.claim
    def other_worker_wins(key, candidate):
        real_claim(key, {'created_at': time.time(),
                         'messages': [{'text': 'theirs', 'retry_key': 'their-key', 'sent': False}]})
        return False
    monkeypatch.setattr(recommend, 'claim', other_worker_wins)
    deliver('fixture', KEY, ['ours'], False, 100)
    assert line.calls == ['their-key'] and list(line.accepted.values()) == ['theirs']


def test_low_quota_keeps_the_unsent_entry_for_later(line):
    put(KEY, {'created_at': time.time(),
              'messages': [{'text': 'x', 'retry_key': 'k', 'sent': False}]})
    with pytest.raises(RankingBlocked) as exc:
        deliver('fixture', KEY, [], False, 5)
    assert exc.value.reason == 'line_quota_insufficient' and line.calls == []
    assert get(KEY)['messages'][0]['sent'] is False
