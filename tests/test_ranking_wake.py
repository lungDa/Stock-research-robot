from datetime import datetime

import pytest

from app.services.freshness import TAIPEI
from jobs import ranking_wake as rw

DAY = '2026-12-17'


def at(h, m, s=0, day=17):
    return datetime(2026, 12, day, h, m, s, tzinfo=TAIPEI)


class Fake:
    """Clock, lease, budget, GitHub and stored results in memory."""

    def __init__(self, start, session=True):
        self.t = start.timestamp()
        self.store = {}
        self.sent = []
        self.budget = {}
        self.lease = None
        self.session_value = session
        self.on_send = None
        self.run_done = False      # What GitHub says about a dispatched run.
        self.renew_ok = True
        self.next_owner = 0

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

    def write(self, key, value):
        self.store[key] = value

    def claim(self, key, value):
        if key in self.store:
            return False
        self.store[key] = value
        return True

    def send(self, workflow, inputs, env):
        self.sent.append((self.now().strftime('%H:%M:%S'), workflow, inputs))
        if self.on_send:
            self.on_send(self, workflow, inputs)
        return len(self.sent)

    def finished_run(self, run_id, env):
        return self.run_done

    def acquire(self, key, seconds):
        if self.lease and self.lease[1] > self.t:
            return None
        self.next_owner += 1
        self.lease = (f'o{self.next_owner}', self.t + seconds)
        return self.lease[0]

    def renew(self, key, owner, seconds):
        if not self.renew_ok or not self.lease or self.lease[0] != owner or self.lease[1] <= self.t:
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

    def result(self, slot, outcome, delay=120, **extra):
        self.store[f'jobs:github_ranking_latest:{DAY}:{slot}'] = {
            'at': self.t + delay, 'diagnostic': {'outcome': outcome, **extra}}

    def run(self):
        return rw.run({}, clock=self.clock, sleep=self.sleep, session=self.session, read=self.read,
                      write=self.write, send=self.send, finished_run=self.finished_run, acquire=self.acquire,
                      renew=self.renew, release=self.release, reserve=self.reserve, used=self.used,
                      claim=self.claim)

    def workers(self):
        return [(s[0], s[2]['slot']) for s in self.sent if s[1] == 'recommendations.yml']

    def chain(self, until_hour=24):
        """Run, then every fresh run a relay asks for, like GitHub would."""
        runs = [self.run()]
        while runs[-1]['state'] == 'relayed' and self.now().hour < until_hour and len(runs) < 20:
            runs.append(self.run())
        return runs


def succeed(f, wf, inputs):
    if wf == 'recommendations.yml':
        f.result(inputs['slot'], 'top10_api_accepted')


def morning_done(fake):
    fake.store[f'jobs:github_ranking_completed:{DAY}:morning'] = {'at': 0}


def test_dispatches_one_slot_with_catch_up_on_time_all_day():
    fake = Fake(at(10, 27))
    fake.on_send = succeed
    runs = fake.chain()
    assert runs[-1]['state'] == 'done_for_today'
    assert fake.workers() == [('11:30:00', 'morning'), ('19:30:00', 'evening')]
    assert fake.sent[0][2] == {'slot': 'morning', 'catch_up': 'true', 'send': 'true'}
    assert fake.lease is None
    assert fake.store[f'jobs:github_ranking_completed:{DAY}:evening']


@pytest.mark.parametrize('start', [(6, 0), (6, 20), (6, 30), (6, 34), (6, 35), (13, 0), (13, 54), (14, 0)])
def test_any_start_time_dispatches_exactly_at_the_slot(start):
    # Regression: no hand-over in the last minutes before a slot.
    fake = Fake(at(*start))
    fake.on_send = succeed
    morning = start < (11, 30)
    if not morning:
        morning_done(fake)
    fake.chain()
    assert fake.workers()[0] == (('11:30:00', 'morning') if morning else ('19:30:00', 'evening'))
    slot = at(11, 30) if morning else at(19, 30)
    relays = [at(*map(int, s[0].split(':'))) for s in fake.sent if s[1] == 'ranking-wake.yml']
    assert all((slot - r).total_seconds() >= rw.RELAY_AHEAD for r in relays if r < slot)


def test_retries_every_ten_minutes_when_the_run_ends_without_success():
    fake = Fake(at(19, 0))
    morning_done(fake)
    tries = []

    def answer(f, wf, inputs):
        if wf == 'recommendations.yml':
            tries.append(1)
            f.result('evening', 'failed' if len(tries) < 3 else 'top10_api_accepted', reason='target_quotes_missing')
    fake.on_send = answer
    fake.run_done = True
    assert fake.run()['state'] == 'done_for_today'
    assert [w[0] for w in fake.workers()] == ['19:30:00', '19:40:00', '19:50:00']


def test_waits_for_a_running_worker_and_stops_at_the_cap():
    fake = Fake(at(19, 30))
    morning_done(fake)
    runs = fake.chain()
    times = [w[0] for w in fake.workers()]
    assert times[:3] == ['19:30:00', '20:00:00', '20:30:00']  # Running: wait RESULT_WAIT.
    assert runs[-1]['state'] == 'unfinished' and runs[-1]['slots'] == ['evening']
    fake2 = Fake(at(19, 30))
    morning_done(fake2)
    fake2.run_done = True  # Finished without a result: retry after RETRY_EVERY.
    runs = fake2.chain()
    assert len(fake2.workers()) == rw.RETRY_CAP
    assert fake2.workers()[1][0] == '19:40:00'
    assert runs[-1]['state'] == 'unfinished'


def test_evening_is_not_delayed_by_morning_retries_or_a_failing_post():
    fake = Fake(at(19, 10))
    fake.on_send = lambda f, wf, inputs: f.result(inputs['slot'], 'failed')
    fake.run_done = True
    fake.run()
    # 19:10 and the 19:20 retry is inside the quiet window: held until evening went out.
    assert fake.workers()[:3] == [('19:10:00', 'morning'), ('19:30:00', 'evening'), ('19:30:00', 'morning')]
    fake = Fake(at(19, 29, 59))
    calls = []

    def slow(f, wf, inputs):
        calls.append(inputs['slot'])
        f.sleep(8)
        if inputs['slot'] == 'morning':
            raise RuntimeError('http_503')
        f.result('evening', 'already_sent', delay=0)
    fake.on_send = slow
    fake.run()
    assert fake.workers()[:2] == [('19:30:00', 'evening'), ('19:30:08', 'morning')]


def test_hand_over_before_evening_even_while_morning_is_pending():
    fake = Fake(at(13, 52))
    fake.run_done = False  # Morning runs never finish.
    fake.chain()
    relays = [at(*map(int, s[0].split(':'))) for s in fake.sent if s[1] == 'ranking-wake.yml']
    before = [r for r in relays if r < at(19, 30)]
    assert before and all((at(19, 30) - r).total_seconds() >= rw.RELAY_AHEAD for r in before)
    assert ('19:30:00', 'evening') in fake.workers()


def test_another_runs_failure_does_not_end_our_running_worker():
    fake = Fake(at(19, 30))
    morning_done(fake)
    fake.run_done = False
    fake.on_send = lambda f, wf, inputs: f.result('evening', 'failed', delay=60)  # e.g. a cron run.
    fake.chain()
    assert [w[0] for w in fake.workers()][:2] == ['19:30:00', '20:00:00']


def test_one_slot_result_does_not_end_the_other_slot_wait():
    fake = Fake(at(19, 30))
    fake.on_send = lambda f, wf, inputs: f.result('evening', 'already_sent') if inputs['slot'] == 'evening' else None
    fake.run_done = False
    fake.chain()
    morning = [w[0] for w in fake.workers() if w[1] == 'morning']
    assert morning[:2] == ['19:30:00', '20:00:00']


def test_late_trigger_never_counts_tomorrow_and_reports_the_miss():
    fake = Fake(at(23, 29, 55))
    morning_done(fake)
    fake.on_send = lambda f, wf, inputs: f.sleep(10)
    runs = fake.chain()
    assert runs[-1]['state'] == 'unfinished' and runs[-1]['slots'] == ['evening']
    assert fake.now() <= at(0, 0, 1, day=18)
    assert all(k.endswith(DAY + ':evening') for k in fake.budget)


def test_no_dispatch_after_the_lease_is_lost():
    fake = Fake(at(19, 30))
    morning_done(fake)
    fake.session = lambda day: fake.sleep(181) or True  # Runner paused past the lease.
    assert fake.run()['state'] == 'lease_lost'
    assert fake.workers() == []


def test_dispatch_failure_keeps_waiting_and_completion_is_sticky():
    fake = Fake(at(11, 30))
    calls = []

    def answer(f, wf, inputs):
        calls.append(wf)
        if len(calls) <= 3:
            raise RuntimeError('http_503')  # First dispatch: all three tries fail.
        succeed(f, wf, inputs)
    fake.on_send = answer
    result = fake.run()
    assert result['dispatch_errors'] == {'morning': 3} and result['dispatched'] == {'morning': 1}
    assert [s[0] for s in fake.sent[:4]] == ['11:30:00', '11:31:00', '11:32:00', '11:33:00']
    assert fake.store[f'jobs:github_ranking_completed:{DAY}:morning']
    fake.result('morning', 'failed')  # A later failed run overwrites the latest record.
    fresh = Fake(at(12, 0))
    fresh.store = fake.store
    fresh.run()
    assert [w for w in fresh.workers() if w[1] == 'morning'] == []


def test_permanent_dispatch_error_is_not_retried():
    fake = Fake(at(11, 30))

    def refuse(f, wf, inputs):
        raise rw.PermanentDispatchError('http_403')
    fake.on_send = refuse
    out = fake.run()
    assert out['state'] == 'dispatch_refused' and len(fake.sent) == 1
    assert fake.lease is None


def test_uncertain_post_is_treated_like_a_started_run():
    fake = Fake(at(11, 30))

    def unclear(f, wf, inputs):
        raise rw.UncertainDispatchError('read_timeout')
    fake.on_send = unclear
    fake.run()
    assert [s[0] for s in fake.sent[:2]] == ['11:30:00', '11:40:00']


def test_fresh_run_keeps_the_pacing_of_the_previous_one():
    fake = Fake(at(12, 0))
    fake.store[f'ranking:wake:last:{DAY}:morning'] = {'at': at(11, 58).timestamp(), 'run_id': 7, 'accepted': True}
    fake.run_done = True
    fake.on_send = succeed
    fake.run()
    assert fake.workers()[0] == ('12:08:00', 'morning')


def test_relay_failure_recovers_once_then_reports():
    fake = Fake(at(6, 0))
    fake.on_send = lambda f, wf, inputs: (_ for _ in ()).throw(RuntimeError('http_500')) \
        if wf == 'ranking-wake.yml' else succeed(f, wf, inputs)
    out = fake.run()
    assert fake.workers()[0] == ('11:30:00', 'morning')
    assert out['state'] == 'relay_failed'
    assert fake.lease is None


def test_second_copy_too_early_holiday():
    fake = Fake(at(12, 58))
    fake.lease = ('other', fake.t + 100)
    assert fake.run() == {'state': 'already_waiting'}
    assert Fake(at(5, 59)).run() == {'state': 'too_early'}
    assert Fake(at(9, 0), session=False).run()['state'] == 'closed'


def test_unknown_status_of_our_run_keeps_waiting_despite_other_failures():
    fake = Fake(at(19, 30))
    morning_done(fake)
    fake.finished_run = lambda run_id, env: None  # GitHub cannot be read.
    fake.on_send = lambda f, wf, inputs: f.result('evening', 'failed', delay=60)
    fake.chain()
    assert [w[0] for w in fake.workers()][:2] == ['19:30:00', '20:00:00']


def test_no_retry_right_before_the_next_slot():
    fake = Fake(at(19, 16))
    fake.run_done = True
    fake.on_send = lambda f, wf, inputs: f.result(inputs['slot'], 'failed' if inputs['slot'] == 'morning'
                                                  else 'already_sent')
    fake.run()
    assert fake.workers()[:3] == [('19:30:00', 'evening'), ('19:30:00', 'morning'), ('19:40:00', 'morning')]


def test_failed_evening_post_is_retried_before_any_morning_retry():
    fake = Fake(at(19, 30))
    fake.run_done = True
    calls = []

    def answer(f, wf, inputs):
        calls.append(inputs['slot'])
        if len(calls) == 1:
            raise RuntimeError('http_503')
        f.result(inputs['slot'], 'already_sent')
    fake.on_send = answer
    fake.run()
    assert fake.workers()[:3] == [('19:30:00', 'evening'), ('19:31:00', 'evening'), ('19:31:00', 'morning')]


def test_older_slot_waits_while_the_newer_slots_run_is_pending():
    fake = Fake(at(19, 30))
    fake.run_done = False  # Evening run queued behind another worker.
    fake.chain()
    workers = fake.workers()
    assert workers[:2] == [('19:30:00', 'evening'), ('20:00:00', 'evening')] or \
        [w for w in workers if w[0] == '19:30:00'] == [('19:30:00', 'evening')]
    assert ('19:30:00', 'morning') not in workers


def test_capped_newer_slot_with_a_pending_run_still_blocks_the_older_one():
    fake = Fake(at(19, 30))
    fake.run_done = False
    calls = []

    def answer(f, wf, inputs):
        calls.append(inputs['slot'])
        if len(calls) < rw.RETRY_CAP:
            raise RuntimeError('http_503')  # Nine failed evening POSTs, the tenth is taken and queues.
    fake.on_send = answer
    fake.run()
    workers = fake.workers()
    assert [w[1] for w in workers[:rw.RETRY_CAP]] == ['evening'] * rw.RETRY_CAP
    assert workers[rw.RETRY_CAP] == ('20:09:00', 'morning')  # Only after that run's RESULT_WAIT.


def test_capped_newer_slot_whose_last_post_failed_does_not_block_or_crash():
    fake = Fake(at(19, 30))
    fake.run_done = True

    def answer(f, wf, inputs):
        if inputs['slot'] == 'evening':
            raise RuntimeError('http_503')  # Every evening POST fails until the cap.
        f.result('morning', 'already_sent')
    fake.on_send = answer
    out = fake.run()
    workers = fake.workers()
    assert [w[1] for w in workers[:rw.RETRY_CAP]] == ['evening'] * rw.RETRY_CAP
    assert workers[rw.RETRY_CAP] == ('19:39:00', 'morning')  # Right after the last evening POST.
    assert out['state'] == 'unfinished' and out['slots'] == ['evening']
