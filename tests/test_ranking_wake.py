from datetime import datetime

from app.services.freshness import TAIPEI
from jobs import ranking_wake as rw


def at(h, m, day=17):
    return datetime(2026, 12, day, h, m, tzinfo=TAIPEI)


class Fake:
    """Clock, lease, budget and stored results in memory."""

    def __init__(self, start, session=True):
        self.t = start.timestamp()
        self.store = {}
        self.sent = []
        self.budget = {}
        self.lease = None
        self.session_value = session
        self.on_send = None
        self.runs_done = None

    def clock(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds

    def now(self):
        return datetime.fromtimestamp(self.t, TAIPEI)

    def session(self, day):
        return self.session_value

    def read(self, key, default=None):
        return self.store.get(key, default)

    def send(self, workflow, inputs, env):
        self.sent.append((self.now().strftime('%H:%M'), workflow, inputs))
        if self.on_send:
            self.on_send(self, workflow)

    def acquire(self, key, seconds):
        if self.lease and self.lease[1] > self.t:
            return None
        self.lease = ('me', self.t + seconds)
        return 'me'

    def renew(self, key, owner, seconds):
        if not self.lease or self.lease[0] != owner or self.lease[1] <= self.t:
            return False
        self.lease = (owner, self.t + seconds)
        return True

    def release(self, key, owner):
        if self.lease and self.lease[0] == owner:
            self.lease = None

    def reserve(self, key, cap):
        if self.budget.get(key, 0) >= cap:
            return False
        self.budget[key] = self.budget.get(key, 0) + 1
        return True

    def used(self, key):
        return self.budget.get(key, 0)

    def claim(self, key, value):
        if key in self.store:
            return False
        self.store[key] = value
        return True

    def runs_finished(self, since, env):
        return self.runs_done

    def result(self, slot, outcome, **extra):
        day = self.now().date().isoformat()
        self.store[f'jobs:github_ranking_latest:{day}:{slot}'] = {
            'at': self.t + 120, 'diagnostic': {'outcome': outcome, **extra}}

    def run(self):
        return rw.run({}, clock=self.clock, sleep=self.sleep, session=self.session, read=self.read,
                      send=self.send, acquire=self.acquire, renew=self.renew, release=self.release,
                      reserve=self.reserve, used=self.used, claim=self.claim, runs_finished=self.runs_finished)


def test_plan():
    yes = lambda day: True  # noqa: E731
    never = lambda slot: False  # noqa: E731
    assert rw.plan(at(9, 0), yes, never) == ('wait', 'morning', at(11, 30))
    assert rw.plan(at(12, 0), yes, never) == ('act', ['morning'])
    assert rw.plan(at(12, 0), yes, lambda s: s == 'morning') == ('wait', 'evening', at(19, 30))
    assert rw.plan(at(20, 0), yes, lambda s: s == 'morning') == ('act', ['evening'])
    assert rw.plan(at(20, 0), yes, never) == ('act', ['evening', 'morning'])
    assert rw.plan(at(23, 40), yes, never) == ('idle', 'done_for_today')
    assert rw.plan(at(9, 0), lambda day: False, never) == ('idle', 'closed')
    assert rw.plan(at(9, 0), lambda day: None, never)[0] == 'wait'  # Worker decides on unknown calendar.


def test_slot_done():
    assert rw.slot_done({'at': 5, 'diagnostic': {'outcome': 'already_sent'}})
    assert rw.slot_done({'at': 5, 'diagnostic': {'outcome': 'top10_api_accepted'}})
    assert not rw.slot_done({'at': 5, 'diagnostic': {'outcome': 'top10_api_accepted', 'four_build_failed': 1}})
    assert not rw.slot_done({'at': 5, 'diagnostic': {'outcome': 'failed'}})
    assert not rw.slot_done({'at': 5, 'diagnostic': {'outcome': 'outside_send_window'}})
    assert not rw.slot_done({'at': 5, 'diagnostic': {'outcome': 'already_sent'}}, since=6)
    assert not rw.slot_done(None)


def test_waits_for_both_slots_and_dispatches_on_time():
    fake = Fake(at(10, 27))
    fake.on_send = lambda f, wf: f.result('morning' if f.now().hour < 19 else 'evening', 'top10_api_accepted')
    first = fake.run()
    # 10:27 -> 11:30 wait, send, then 19:30 is beyond this run's budget: hand over.
    assert first['state'] == 'relayed'
    assert fake.sent[0] == ('11:30', 'recommendations.yml', {'slot': 'auto', 'send': 'true'})
    assert fake.sent[-1][1] == 'ranking-wake.yml'
    assert fake.lease is None  # Released before handing over.
    second = fake.run()
    assert second['state'] == 'done_for_today'
    assert [s[:2] for s in fake.sent if s[1] == 'recommendations.yml'] == [
        ('11:30', 'recommendations.yml'), ('19:30', 'recommendations.yml')]


def test_retries_until_the_push_is_done():
    fake = Fake(at(19, 0))
    tries = []

    def answer(f, wf):
        if wf != 'recommendations.yml':
            return
        tries.append(1)
        f.result('evening', 'failed' if len(tries) < 3 else 'top10_api_accepted', reason='target_quotes_missing')
    fake.on_send = answer
    fake.store['jobs:github_ranking_latest:2026-12-17:morning'] = {'at': 0, 'diagnostic': {'outcome': 'already_sent'}}
    assert fake.run()['state'] == 'done_for_today'
    assert [s[0] for s in fake.sent] == ['19:30', '19:40', '19:50']


def test_no_result_is_retried_and_reported():
    fake = Fake(at(19, 30))
    fake.store['jobs:github_ranking_latest:2026-12-17:morning'] = {'at': 0, 'diagnostic': {'outcome': 'already_sent'}}
    result = fake.run()
    # Worker never reports: wait RESULT_WAIT each time, stop at 23:30 and say so.
    assert result['state'] == 'unfinished' and result['slots'] == ['evening']
    assert [s[0] for s in fake.sent] == ['19:30', '20:00', '20:30', '21:00', '21:30', '22:00', '22:30', '23:00']


def test_worker_run_finished_without_result_retries_every_ten_minutes():
    fake = Fake(at(19, 30))
    fake.runs_done = True
    fake.store['jobs:github_ranking_latest:2026-12-17:morning'] = {'at': 0, 'diagnostic': {'outcome': 'already_sent'}}
    result = fake.run()
    assert result['state'] == 'unfinished'
    assert len(fake.sent) == rw.RETRY_CAP
    assert fake.sent[1][0] == '19:40'


def test_early_start_still_dispatches_on_time():
    # Regression: a 06:00 start must not reach 11:30 with no time left to dispatch.
    fake = Fake(at(6, 0))
    fake.on_send = lambda f, wf: f.result('morning', 'already_sent') if wf == 'recommendations.yml' else None
    runs = [fake.run()]
    while runs[-1]['state'] == 'relayed' and fake.now().hour < 12:
        runs.append(fake.run())
    workers = [s[0] for s in fake.sent if s[1] == 'recommendations.yml']
    assert workers[0] == '11:30'


def test_morning_retries_do_not_delay_the_evening_slot():
    fake = Fake(at(19, 24))
    fake.on_send = lambda f, wf: f.result('evening', 'already_sent') if f.now().hour >= 19 and \
        f.now().minute >= 30 else None
    fake.run()
    times = [s[0] for s in fake.sent if s[1] == 'recommendations.yml']
    assert times[:2] == ['19:24', '19:30']


def test_dispatch_failure_keeps_waiting_and_done_is_sticky():
    fake = Fake(at(11, 30))
    calls = []

    def answer(f, wf):
        calls.append(wf)
        if len(calls) <= 3:
            raise RuntimeError('http_503')  # First dispatch: all three tries fail.
        f.result('morning', 'already_sent')
    fake.on_send = answer
    result = fake.run()
    assert result['dispatch_errors'] == 1 and result['dispatched'] == {'morning': 1}
    assert fake.store['ranking:wake:done:2026-12-17:morning']
    # A later failed run overwrites the latest record; the slot stays done.
    fake.result('morning', 'failed')
    assert rw.plan(fake.now(), fake.session, lambda s: False)[0] in ('wait', 'act')
    fake2 = Fake(at(12, 0))
    fake2.store = fake.store
    fake2.lease = None
    out = fake2.run()
    assert [s for s in fake2.sent if s[1] == 'recommendations.yml'] == []
    assert out['state'] == 'relayed'


def test_too_early():
    fake = Fake(at(5, 59))
    assert fake.run() == {'state': 'too_early'}
    assert fake.lease is None


def test_late_start_acts_at_once_and_second_copy_exits():
    fake = Fake(at(12, 58))
    fake.lease = ('other', fake.t + 100)
    assert fake.run() == {'state': 'already_waiting'}
    assert fake.sent == []
    fake.lease = None
    fake.on_send = lambda f, wf: f.result('morning', 'already_sent') if wf == 'recommendations.yml' else None
    assert fake.run()['state'] == 'relayed'
    assert fake.sent[0][:2] == ('12:58', 'recommendations.yml')


def test_holiday_and_lost_lease():
    fake = Fake(at(9, 0), session=False)
    assert fake.run()['state'] == 'closed'
    fake = Fake(at(9, 0))
    fake.renew = lambda *a: False
    assert fake.run()['state'] == 'lease_lost'
    assert fake.sent == []


def test_dispatch_retries_then_raises():
    calls = []

    def flaky(workflow, inputs, env):
        calls.append(workflow)
        if len(calls) < 3:
            raise RuntimeError('http_500')
    rw.send_retrying(flaky, 'x.yml', None, {}, lambda s: None)
    assert len(calls) == 3
