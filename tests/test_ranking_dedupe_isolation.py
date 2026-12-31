"""One send identity per report, a lease that guards every send, and Top 10 / four-mode isolation."""
import json

import pytest

from app import db
from app.day_trader import reporting
from jobs import recommend
from tests.test_ranking_build_isolation import NOW, worker  # noqa: F401  (fixture)


def _events(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"')]


def test_two_workers_that_both_found_no_outbox_send_one_identity(monkeypatch):
    """Real database: the second creator loses the insert and sends the winner's entries."""
    db.init_db()
    key = 'recommendations:outbox:test-race:morning:someone'
    sent = []
    monkeypatch.setattr(recommend, 'push', lambda user, text, retry: sent.append((text, retry)) or
                        {'delivery_status': 'api_accepted_only'})
    real_get = recommend.get
    seen = {'first': True}

    def stale_get(k, default=None):
        # Worker B read "no outbox" just before worker A inserted its own.
        if k == key and seen['first']:
            seen['first'] = False
            assert db.claim(k, {'created_at': __import__('time').time(),
                                'messages': [{'text': 'report from A', 'retry_key': 'retry-A', 'sent': False}]})
            return None
        return real_get(k, default)
    monkeypatch.setattr(recommend, 'get', stale_get)
    recommend.deliver('someone', key, ['report from B'], False, 100)
    assert sent == [('report from A', 'retry-A')]
    assert real_get(key)['messages'][0]['sent'] is True


def test_resend_call_never_creates_an_empty_outbox(monkeypatch):
    store = {}
    monkeypatch.setattr(recommend, 'get', lambda k, d=None: store.get(k, d))
    monkeypatch.setattr(recommend, 'claim', lambda *a: pytest.fail('must not create'))
    assert recommend.deliver('someone', 'gone', [], False, 50) == 50
    assert store == {}


def test_no_push_once_the_worker_lease_is_lost(worker, monkeypatch, capsys):
    store, pushes = worker
    from tests import ranking_store
    state = ranking_store.install(monkeypatch, recommend, store)
    state['renew'] = False
    with pytest.raises(recommend.RankingBlocked) as exc:
        recommend.run_with_diagnostics('evening', source='github', dry_run=False, now=NOW)
    assert exc.value.reason == 'worker_lease_lost'
    assert pushes == []
    assert _events(capsys)[-1]['reason'] == 'worker_lease_lost'


def test_lease_lost_after_a_push_stops_the_other_report(worker, monkeypatch):
    store, pushes = worker
    from tests import ranking_store
    state = ranking_store.install(monkeypatch, recommend, store)
    real_push = recommend.push

    def push_then_lose(user, message, key):
        receipt = real_push(user, message, key)
        state['renew'] = False  # Another worker took over while this push was in flight.
        return receipt
    monkeypatch.setattr(recommend, 'push', push_then_lose)
    with pytest.raises(recommend.RankingBlocked) as exc:
        recommend.run('evening', dry_run=False, now=NOW)
    assert exc.value.reason == 'worker_lease_lost'
    assert [p[0] for p in pushes] == ['top10 report']  # Four-mode never sends without the lease.
    outbox = store['recommendations:outbox:' + str(NOW.date()) + ':evening:test-person']
    assert outbox['messages'][0]['sent'] is False  # A worker without the lease writes nothing.


def test_top10_goes_first_and_its_failure_does_not_block_four(worker, monkeypatch, capsys):
    store, pushes = worker

    def missing(*a):
        raise recommend.RankingBlocked('target_quotes_missing', 'none')
    monkeypatch.setattr(recommend, 'collect', missing)
    with pytest.raises(recommend.RankingBlocked) as exc:
        recommend.run_with_diagnostics('evening', source='github', dry_run=False, now=NOW)
    assert exc.value.reason == 'target_quotes_missing'
    assert [p[0] for p in pushes] == ['four-mode report']
    event = _events(capsys)[-1]
    assert event['outcome'] == 'failed' and event['four_rank_messages_accepted'] == 1


def test_four_settings_failure_still_sends_top10_and_reports_partial(worker, monkeypatch):
    store, pushes = worker

    def broken(user):
        raise RuntimeError('settings unreadable')
    monkeypatch.setattr(reporting, 'preferences', broken)
    result = recommend.run('evening', dry_run=False, now=NOW)
    assert result['status'] == 'partial' and result['four_build_failed'] == 1
    assert [p[0] for p in pushes] == ['top10 report']


def test_four_timeout_keeps_top10_sent_and_retry_sends_only_four(worker, monkeypatch):
    store, pushes = worker
    real = reporting.refresh_cached
    monkeypatch.setattr(recommend, 'FOUR_BUDGET', -1)
    with pytest.raises(TimeoutError):
        recommend.run('evening', dry_run=False, now=NOW)
    assert [p[0] for p in pushes] == ['top10 report']
    monkeypatch.setattr(recommend, 'FOUR_BUDGET', 240)
    monkeypatch.setattr(reporting, 'refresh_cached', real)
    recommend.run('evening', dry_run=False, now=NOW)
    assert [p[0] for p in pushes] == ['top10 report', 'four-mode report']


def test_top10_does_not_change_the_rows_four_mode_gets(worker, monkeypatch):
    store, pushes = worker
    seen = {}
    monkeypatch.setattr(recommend, 'ranking_snapshots', lambda target: {
        'TW': {'2330': {'date': str(target)}, '_meta': {'complete': True}},
        'TWO': {'6488': {'date': '1999-01-01'}, '_meta': {'complete': True}}})  # Top 10 empties TWO.

    def refresh(user, day, snapshots=None, deadline=None, **_):
        seen['TWO'] = snapshots['TWO']
        return {'rankings': {'sample': ['one']}}
    monkeypatch.setattr(reporting, 'refresh_cached', refresh)
    recommend.run('evening', dry_run=False, now=NOW)
    assert seen['TWO'] == {'6488': {'date': '1999-01-01'}, '_meta': {'complete': True}}


def test_top10_settings_error_still_sends_four_then_reports_it(worker, monkeypatch):
    store, pushes = worker
    monkeypatch.setattr(recommend, 'preferences', lambda user: {})  # No 'enabled' key.
    with pytest.raises(KeyError):
        recommend.run('evening', dry_run=False, now=NOW)
    assert [p[0] for p in pushes] == ['four-mode report']


def test_four_outbox_read_error_does_not_stop_top10(worker, monkeypatch):
    store, pushes = worker
    real_get = recommend.get

    def get(key, default=None):
        if key.startswith('four_rankings:outbox:'):
            raise RuntimeError('read failed')
        return real_get(key, default)
    monkeypatch.setattr(recommend, 'get', get)
    result = recommend.run('evening', dry_run=False, now=NOW)
    assert result['status'] == 'partial'
    assert [p[0] for p in pushes] == ['top10 report']


def test_stored_four_outbox_is_resent_even_when_market_rows_fail(worker, monkeypatch):
    store, pushes = worker
    monkeypatch.setattr(recommend, 'member_users', lambda: ['test-person', 'other'])
    monkeypatch.setattr(recommend, 'preferences', lambda user: {'enabled': False})
    store['four_rankings:outbox:' + str(NOW.date()) + ':evening:test-person'] = {
        'created_at': __import__('time').time(),
        'messages': [{'text': 'saved four', 'retry_key': 'k1', 'sent': False}]}

    def broken(target):
        raise RuntimeError('market feed down')
    monkeypatch.setattr(recommend, 'ranking_snapshots', broken)
    with pytest.raises(RuntimeError):
        recommend.run('evening', dry_run=False, now=NOW)
    assert pushes[0] == ('saved four', 'k1')


def test_rejected_top10_push_does_not_use_up_quota_for_four(worker, monkeypatch):
    store, pushes = worker
    from requests import HTTPError, Response
    monkeypatch.setattr(recommend, 'quota', lambda: 6)

    def push(user, message, key):
        if message == 'top10 report':
            response = Response()
            response.status_code = 400
            raise HTTPError(response=response)
        pushes.append((message, key))
        return {'delivery_status': 'api_accepted_only'}
    monkeypatch.setattr(recommend, 'push', push)
    with pytest.raises(recommend.RankingBlocked) as exc:
        recommend.run('evening', dry_run=False, now=NOW)
    assert exc.value.reason == 'line_push_request_rejected'
    assert [p[0] for p in pushes] == ['four-mode report']


@pytest.mark.parametrize('prefix,setting', [('four_rankings', 'four'), ('recommendations', 'top10')])
def test_one_rejected_stored_message_does_not_block_other_people(worker, monkeypatch, prefix, setting):
    store, pushes = worker
    from requests import HTTPError, Response
    monkeypatch.setattr(recommend, 'member_users', lambda: ['alice', 'bob'])
    if setting == 'four':
        monkeypatch.setattr(recommend, 'preferences', lambda user: {'enabled': False})
    else:
        monkeypatch.setattr(reporting, 'preferences', lambda user: {'enabled': False})
    store[f'{prefix}:outbox:{NOW.date()}:evening:bob'] = {
        'created_at': __import__('time').time(),
        'messages': [{'text': 'bad stored message', 'retry_key': 'kb', 'sent': False}]}
    real_push = recommend.push

    def push(user, message, key):
        if message == 'bad stored message':
            response = Response()
            response.status_code = 400
            raise HTTPError(response=response)
        return real_push(user, message, key)
    monkeypatch.setattr(recommend, 'push', push)
    for _ in range(2):
        with pytest.raises(recommend.RankingBlocked) as exc:
            recommend.run('evening', dry_run=False, now=NOW)
        assert exc.value.reason == 'line_push_request_rejected'
    sent = [p[0] for p in pushes]
    assert sent == ['four-mode report' if setting == 'four' else 'top10 report']  # Alice once, not blocked.
