import threading
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.services import workflow_scheduler as ws

TPE = ZoneInfo('Asia/Taipei')


def local(*args):
    return datetime(*args, tzinfo=TPE)


def test_slots_pick_the_latest_due_time_within_grace_and_respect_weekdays():
    # Thursday 2026-12-31 13:20: ranking-wake 13:11 is due (grace 45), 09:41 is past grace.
    due = dict((w, s) for w, s, _ in ws.slots(local(2026, 12, 31, 13, 20)))
    assert due['ranking-wake.yml'] == local(2026, 12, 31, 13, 11).astimezone(timezone.utc)
    assert due['data-refresh.yml'] == local(2026, 12, 31, 12, 11).astimezone(timezone.utc)   # grace 90
    # Saturday: no ranking-wake; data-refresh runs every day.
    due = dict((w, s) for w, s, _ in ws.slots(local(2027, 1, 2, 6, 30)))
    assert 'ranking-wake.yml' not in due and 'data-refresh.yml' in due
    # Just after midnight the 23:11 slot of the day before is still within its grace.
    due = dict((w, s) for w, s, _ in ws.slots(local(2027, 1, 1, 0, 30)))
    assert due['data-refresh.yml'] == local(2026, 12, 31, 23, 11).astimezone(timezone.utc)
    assert ws.slots(local(2026, 12, 31, 2, 0)) == []


def scheduler(now, claimed, sent, answers=None):
    def claim(key, value):
        if key in claimed:
            return False
        claimed[key] = value
        return True
    answers = list(answers or [])
    def send(workflow, inputs, token, repo):
        sent.append(workflow)
        return answers.pop(0) if answers else 'accepted'
    return ws.Scheduler('t', 'o/r', claim=claim, send=send, clock=lambda: now['t'], sleep=lambda s: None)


def test_two_instances_and_repeated_ticks_send_one_dispatch_per_slot():
    now = {'t': local(2026, 12, 31, 13, 12)}
    claimed, sent = {}, []
    a, b = scheduler(now, claimed, sent), scheduler(now, claimed, sent)
    for _ in range(3):
        a.tick(); b.tick()
    assert sorted(sent) == ['data-refresh.yml', 'ranking-wake.yml']
    assert a.counts == {'accepted': 2} and b.counts == {'duplicate': 2}
    calls = []
    b.claim = lambda key, value: calls.append(key) or False
    b.tick()
    assert calls == []   # A slot this process already tried is not read again.


def test_a_restart_inside_grace_does_not_resend_but_a_new_slot_goes():
    now = {'t': local(2026, 12, 31, 13, 12)}
    claimed, sent = {}, []
    scheduler(now, claimed, sent).tick()
    restarted = scheduler(now, claimed, sent)
    restarted.tick()
    assert sent.count('ranking-wake.yml') == 1 and restarted.counts == {'duplicate': 2}
    now['t'] = local(2026, 12, 31, 17, 12)
    restarted.tick()
    assert sent.count('ranking-wake.yml') == 2


def test_claim_errors_fail_closed_and_only_5xx_or_429_is_retried():
    now = {'t': local(2026, 12, 31, 9, 42)}
    claimed, sent = {}, []
    s = scheduler(now, claimed, sent, answers=['rejected_502', 'rejected_429', 'accepted'])
    s.tick()
    assert sent == ['ranking-wake.yml'] * 3 and s.counts == {'accepted': 1}
    now['t'] = local(2026, 12, 31, 13, 12)
    s = scheduler(now, {}, sent := [], answers=['rejected_403'])
    s.schedule = ws.SCHEDULE[:1]
    s.tick()
    assert sent == ['ranking-wake.yml'] and s.counts == {'rejected_403': 1}
    broken = ws.Scheduler('t', 'o/r', claim=lambda k, v: (_ for _ in ()).throw(RuntimeError('db')),
                          send=lambda *a: sent.append('x') or 'accepted', clock=lambda: now['t'])
    broken.tick()
    assert 'x' not in sent and broken.counts == {'claim_error': 2}


def test_off_by_default_and_without_a_token():
    stop = threading.Event()
    assert ws.start({}, stop) is None
    assert ws.start({'RENDER_WORKFLOW_SCHEDULER': '1'}, stop) is None   # No token / SQLite in tests.


def test_post_never_raises_and_reports_the_status():
    class Reply:
        status_code = 204
    assert ws.post('x.yml', {}, 't', 'o/r', requests_post=lambda *a, **k: Reply()) == 'accepted'
    def boom(*a, **k):
        raise TimeoutError()
    assert ws.post('x.yml', {}, 't', 'o/r', requests_post=boom) == 'error_TimeoutError'


def test_scheduled_workflows_accept_a_dispatch_on_main():
    from pathlib import Path
    for workflow, *_ in ws.SCHEDULE:
        text = Path('.github/workflows/' + workflow).read_text(encoding='utf-8')
        assert 'workflow_dispatch' in text, workflow


def test_retries_sleep_twice_at_most_and_stop_ends_them():
    now = {'t': local(2026, 12, 31, 9, 42)}
    naps, sent = [], []
    s = ws.Scheduler('t', 'o/r', claim=lambda k, v: True, send=lambda *a: sent.append(1) or 'rejected_503',
                     clock=lambda: now['t'], sleep=naps.append, schedule=ws.SCHEDULE[:1])
    s.tick()
    assert len(sent) == 3 and naps == [5, 20] and s.counts == {'rejected_503': 1}
    stop = threading.Event(); stop.set()
    s = ws.Scheduler('t', 'o/r', claim=lambda k, v: True, send=lambda *a: sent.append(1) or 'accepted',
                     clock=lambda: now['t'], schedule=ws.SCHEDULE[:1], stop=stop)
    s.tick()
    assert s.counts == {} and s.tried == set()   # Nothing claimed once stopping.


def test_trimming_keeps_the_newest_slots_whatever_the_workflow_name():
    s = ws.Scheduler('t', 'o/r', claim=lambda k, v: False, send=lambda *a: 'accepted', clock=lambda: local(2026, 12, 31, 2, 0))
    s.tried = {f'{ws.PREFIX}{"zz" if i % 2 else "aa"}.yml:2026-12-{1 + i // 24:02d}T{i % 24:02d}:11Z' for i in range(600)}
    newest = max(s.tried, key=lambda k: k.rsplit(':', 2)[-2:])
    s.tick()
    assert len(s.tried) == 200 and newest in s.tried


def test_the_app_starts_and_stops_with_the_scheduler_off():
    from fastapi.testclient import TestClient
    from app.api.server import app
    with TestClient(app) as client:
        assert client.get('/health').json()['status'] == 'ok'


def test_shutdown_leaves_the_next_slot_unclaimed():
    stop = threading.Event()
    claimed = []
    def send(*a):
        stop.set()
        return 'rejected_503'
    s = ws.Scheduler('t', 'o/r', claim=lambda k, v: claimed.append(k) or True, send=send,
                     clock=lambda: local(2026, 12, 31, 17, 12), schedule=ws.SCHEDULE, stop=stop, sleep=lambda x: None)
    assert len(ws.slots(local(2026, 12, 31, 17, 12), ws.SCHEDULE)) == 2   # Two slots due at once.
    s.tick()
    assert len(claimed) == 1


def test_logs_go_to_the_logger_render_shows():
    assert ws.LOG.name == 'uvicorn.error'
