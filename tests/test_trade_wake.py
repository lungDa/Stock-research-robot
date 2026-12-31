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


def test_same_day_restarts_are_capped_and_dispatch_retries():
    state, clock, sleep = clocked(datetime(2026, 12, 16, 10, 0, tzinfo=TAIPEI))
    budget = {}

    def reserve(key, cap):
        budget[key] = budget.get(key, 0) + 1
        return budget[key] <= cap
    tries = []

    def flaky(wf, env):
        tries.append(wf)
        if len(tries) < 3:
            raise RuntimeError('http_500')
    result = tw.run({}, clock=clock, sleep=sleep, is_session=weekday, has_work=lambda d: True,
                    send=flaky, read=lambda k, d=None: d, reserve=reserve)
    assert tries == [tw.WATCHER] * 3 and result['state'] == 'watcher_missing'
    for _ in range(tw.SAME_DAY_RESTARTS - 1):
        tw.run({}, clock=clock, sleep=sleep, is_session=weekday, has_work=lambda d: True,
               send=lambda wf, env: None, read=lambda k, d=None: d, reserve=reserve)
    alerts = []
    result = tw.run({}, clock=clock, sleep=sleep, is_session=weekday, has_work=lambda d: True,
                    send=lambda wf, env: None, read=lambda k, d=None: d, reserve=reserve,
                    alert=lambda e, t: alerts.append(e))
    assert result == {'state': 'failed', 'error': 'restart_cap'} and alerts == ['restart_cap:2026-12-16']


def test_keyless_work_check_ignores_row_macs(monkeypatch):
    """Without the signing key (as in trade-wake.yml) done rows must not look like work."""
    from datetime import date
    from app.trading import live_ledger as ledger
    key = 'k' * 40
    ledger.use_key(key)
    try:
        assert ledger.create_intent(key, 'w' * 20, 'U' + 'a' * 32, {'session': '2026-12-21', 'symbol': '2330'},
                                    now=1_765_000_000)
        row = ledger.get_intent('w' * 20)
        assert ledger.move_intent(row, state='done', reason='test')
    finally:
        ledger.use_key(None)
    monkeypatch.delenv('TRADE_SIGNING_KEY', raising=False)
    from app.trading.live_executor import needs_run
    assert needs_run(date(2026, 12, 22)) is True          # The keyed check sees "row_changed".
    assert tw.keyless_has_work(date(2026, 12, 22)) is False
    ledger.use_key(key)
    try:
        assert ledger.create_intent(key, 'x' * 20, 'U' + 'a' * 32, {'session': '2026-12-22', 'symbol': '2330'},
                                    now=1_765_000_000)
    finally:
        ledger.use_key(None)
    assert tw.keyless_has_work(date(2026, 12, 22)) is True  # Armed for today: real work.


def test_keyless_work_check_still_wakes_on_deleted_row(monkeypatch):
    """A row removed behind the ledger's back still starts the watcher, whose keyed check alerts."""
    from datetime import date
    from sqlalchemy import delete
    from app.db import Session
    from app.trading import live_ledger as ledger
    key = 'k' * 40
    ledger.use_key(key)
    try:
        assert ledger.create_intent(key, 'y' * 20, 'U' + 'a' * 32, {'session': '2026-12-21', 'symbol': '2330'},
                                    now=1_765_000_000)
        assert ledger.move_intent(ledger.get_intent('y' * 20), state='done', reason='test')
    finally:
        ledger.use_key(None)
    assert ledger.unkeyed_problem() == ''
    assert tw.keyless_has_work(date(2026, 12, 22)) is False
    with Session.begin() as s:
        s.execute(delete(ledger.LiveIntent).where(ledger.LiveIntent.id == 'y' * 20))
    assert ledger.unkeyed_problem() == 'manifest_rows'
    assert tw.keyless_has_work(date(2026, 12, 22)) is True


def test_default_work_check_skips_restart_when_ledger_is_quiet(monkeypatch):
    """Started after 08:40 with nothing to do: no restart slot, no dispatch, no alert."""
    calls = []
    monkeypatch.setattr(tw, 'keyless_has_work', lambda day: False)
    _, clock, sleep = clocked(datetime(2026, 12, 22, 8, 41, tzinfo=TAIPEI))
    result = tw.run({}, clock=clock, sleep=sleep, is_session=weekday,
                    send=lambda wf, env: calls.append(wf), alert=lambda *a: calls.append(a),
                    read=lambda k, d=None: d, reserve=lambda *a: calls.append('reserve') or True)
    assert result == {'state': 'nothing'} and calls == []


def test_late_failure_restarts_the_watcher_only_to_settle():
    """The watcher failed at 13:20:05 (2026-12-29): too late for orders, not for the settlement."""
    late = datetime(2026, 12, 16, 13, 20, 40, tzinfo=TAIPEI)
    assert tw.next_target(late, weekday, has_settle=lambda d: True) == (late, None)
    assert tw.next_target(late, weekday)[0].date() == date(2026, 12, 17)
    after = datetime(2026, 12, 16, 13, 58, tzinfo=TAIPEI)
    assert tw.next_target(after, weekday, has_settle=lambda d: True)[0].date() == date(2026, 12, 17)
    state, clock, sleep = clocked(late)
    sent, alerts, keys = [], [], []

    def go(reserve):
        return tw.run({}, clock=clock, sleep=sleep, is_session=weekday, has_work=lambda d: False,
                      has_settle=lambda d: True, send=lambda wf, env: sent.append(wf), read=lambda k, d=None: d,
                      reserve=reserve, alert=lambda e, t: alerts.append(e))
    result = go(lambda key, cap: keys.append((key, cap)) or True)
    assert sent == [tw.WATCHER] and result['state'] == 'watcher_missing'
    assert keys == [('trade:wake:settle:2026-12-16', tw.SETTLE_RESTARTS)] and alerts == ['settle_watchdog:2026-12-16']
    assert go(lambda key, cap: False)['error'] == 'restart_cap' and len(sent) == 1


def test_price_alerts_count_as_work(monkeypatch):
    import jobs.trade_wake as tw
    monkeypatch.setattr(tw, 'keyless_has_work', lambda day: False)
    monkeypatch.setattr(tw, 'alert_work', lambda env: True)
    start = datetime(2026, 12, 14, 20, 0, tzinfo=sl.TAIPEI)
    _, clock, sleep = clocked(start)
    seen = []
    result = tw.run({}, clock=clock, sleep=sleep, is_session=weekday, has_settle=lambda d: False,
                    send=lambda wf, env: seen.append(wf), read=lambda k, d=None: d, reserve=lambda k, c: True)
    assert seen and seen[0] in ('spark-live.yml', 'trade-wake.yml')
    monkeypatch.setattr(tw, 'alert_work', lambda env: (_ for _ in ()).throw(RuntimeError('db')))
    _, clock, sleep = clocked(start)
    assert tw.run({}, clock=clock, sleep=sleep, is_session=weekday, has_settle=lambda d: False,
                  send=lambda wf, env: None, read=lambda k, d=None: d, reserve=lambda k, c: True)['state'] == 'nothing'
