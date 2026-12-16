from datetime import date, datetime

from app.services import spark_live as sl
from app.services.freshness import TAIPEI
from jobs import trade_wake as tw


def weekday(day):
    return day.weekday() < 5


def clocked(start):
    state = {'t': start.timestamp()}

    def sleep(seconds):
        state['t'] += seconds
    return state, (lambda: state['t']), sleep


def test_next_target():
    tue = datetime(2026, 12, 15, 18, 0, tzinfo=TAIPEI)
    assert tw.next_target(tue, weekday) == (datetime(2026, 12, 16, 8, 40, tzinfo=TAIPEI), None)
    fri = datetime(2026, 12, 18, 14, 0, tzinfo=TAIPEI)
    assert tw.next_target(fri, weekday)[0] == datetime(2026, 12, 21, 8, 40, tzinfo=TAIPEI)
    morning = datetime(2026, 12, 15, 10, 0, tzinfo=TAIPEI)
    assert tw.next_target(morning, weekday) == (morning, None)  # Same session, still time: now.
    assert tw.next_target(morning, lambda d: None) == (None, 'calendar_unknown')
    # The first session that actually has work, not just the next session.
    later = tw.next_target(tue, weekday, has_work=lambda d: d >= date(2026, 12, 18))
    assert later == (datetime(2026, 12, 18, 8, 40, tzinfo=TAIPEI), None)
    assert tw.next_target(tue, weekday, has_work=lambda d: False) == (None, 'nothing')


def test_relays_when_the_wait_is_longer_than_one_run():
    state, clock, sleep = clocked(datetime(2026, 12, 15, 18, 0, tzinfo=TAIPEI))
    sent = []
    result = tw.run({}, clock=clock, sleep=sleep, is_session=weekday, has_work=lambda d: True,
                    send=lambda wf, env: sent.append(wf), read=lambda k, d=None: d)
    assert result['state'] == 'relayed' and sent == [tw.SELF]


def test_dispatches_watcher_and_alerts_when_it_does_not_come_up():
    state, clock, sleep = clocked(datetime(2026, 12, 16, 6, 0, tzinfo=TAIPEI))
    sent, alerts = [], []
    result = tw.run({}, clock=clock, sleep=sleep, is_session=weekday, has_work=lambda d: True,
                    send=lambda wf, env: sent.append(wf), read=lambda k, d=None: d,
                    alert=lambda event, text: alerts.append(event))
    assert sent == [tw.WATCHER] and result['state'] == 'watcher_missing' and alerts == ['watchdog:2026-12-16']
    assert datetime.fromtimestamp(state['t'], TAIPEI).time() >= tw.WAKE_AT

    def alive(key, default=None):
        return {'state': 'running', 'at': state['t']} if key == sl.HEARTBEAT_KEY else default
    state['t'] = datetime(2026, 12, 16, 6, 0, tzinfo=TAIPEI).timestamp()
    calls = {'n': 0}

    def read(key, default=None):  # Not running before dispatch, running after.
        calls['n'] += 1
        return alive(key, default) if calls['n'] > 1 else default
    sent.clear()
    result = tw.run({}, clock=clock, sleep=sleep, is_session=weekday, has_work=lambda d: True,
                    send=lambda wf, env: sent.append(wf), read=read)
    assert result['state'] == 'started' and sent == [tw.WATCHER]


def test_nothing_to_do_and_unknown_calendar():
    state, clock, sleep = clocked(datetime(2026, 12, 16, 6, 0, tzinfo=TAIPEI))
    assert tw.run({}, clock=clock, sleep=sleep, is_session=weekday, has_work=lambda d: False,
                  send=None, read=lambda k, d=None: d)['state'] == 'nothing'
    alerts = []
    result = tw.run({}, clock=clock, sleep=sleep, is_session=lambda d: None, has_work=lambda d: True, send=None,
                    read=lambda k, d=None: d, alert=lambda e, t: alerts.append(e))
    assert result['error'] == 'calendar_unknown' and alerts == ['calendar']
