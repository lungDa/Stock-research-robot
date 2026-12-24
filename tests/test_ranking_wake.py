from datetime import datetime

import pytest

from app.services.freshness import TAIPEI
from app.services.ranking_diagnostics import EARLY_LEAD_MINUTES as REAL_LEAD
from jobs import ranking_wake as rw

DAY = '2026-12-17'


@pytest.fixture(autouse=True)
def no_lead(monkeypatch):
    """Most tests below check pacing relative to the dispatch time; they use no lead.
    test_dispatches_early_by_the_lead covers the real lead."""
    from app.services import ranking_diagnostics
    monkeypatch.setattr(ranking_diagnostics, 'EARLY_LEAD_MINUTES', 0)


def at(h, m, s=0, day=17):
    return datetime(2026, 12, day, h, m, s, tzinfo=TAIPEI)


class Fake:
    """Clock, budget, GitHub and stored results in memory."""

    def __init__(self, start, session=True):
        self.t = start.timestamp()
        self.store = {}
        self.sent = []
        self.budget = {}
        self.reads = []            # Times of every database call (the Neon compute cost).
        self.session_value = session
        self.on_send = None
        self.run_done = False      # What GitHub says about a dispatched run.
        self.daily_ran = True      # What GitHub says about today's daily.yml runs (True/False/None).
        self.daily_asked = []
        self.intraday_ran = True
        self.intraday_asked = []
        self.ledger_asked = []

    def clock(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds

    def now(self):
        return datetime.fromtimestamp(self.t, TAIPEI)

    def session(self, day):
        self.reads.append(self.t)  # The calendar lives in the database too.
        return self.session_value

    def read(self, key, default=None):
        self.reads.append(self.t)
        return self.store.get(key, default)

    def write(self, key, value):
        self.reads.append(self.t)
        self.store[key] = value

    def claim(self, key, value):
        self.reads.append(self.t)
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

    def reserve(self, key, cap):
        self.reads.append(self.t)
        if self.budget.get(key, 0) >= cap:
            return False
        self.budget[key] = self.budget.get(key, 0) + 1
        return True

    def used(self, key):
        self.reads.append(self.t)
        return self.budget.get(key, 0)

    def result(self, slot, outcome, delay=120, **extra):
        self.store[f'jobs:github_ranking_latest:{DAY}:{slot}'] = {
            'at': self.t + delay, 'diagnostic': {'outcome': outcome, **extra}}

    def run(self):
        return rw.run({}, clock=self.clock, sleep=self.sleep, session=self.session, read=self.read,
                      write=self.write, send=self.send, finished_run=self.finished_run, reserve=self.reserve,
                      used=self.used, claim=self.claim, daily_since=self.daily_since,
                      intraday_since=self.intraday_since, ledger_since=self.ledger_since,
                      watch=lambda *a, **k: None, digest_since=self.digest_since)

    def digest_since(self, since, env):
        # Production never skips (rw.never_ran); other tests keep their exact dispatch lists.
        return getattr(self, 'digest_ran', True)

    def ledger_since(self, since, env):
        self.ledger_asked.append((self.now().strftime('%H:%M:%S'), since))
        return getattr(self, 'ledger_ran', True)

    def intraday_since(self, since, env):
        self.intraday_asked.append((self.now().strftime('%H:%M:%S'), since))
        return self.intraday_ran

    def daily_since(self, since, env):
        self.daily_asked.append((self.now().strftime('%H:%M:%S'), since))
        return self.daily_ran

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
    assert fake.sent[0][2] == {'slot': 'morning', 'catch_up': 'true', 'send': 'true', 'early': 'true'}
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
    fake.run_done = True  # GitHub reports the evening run finished: its result is read at once.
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
    # GitHub never reports the evening run finished, so its result is found by the
    # REFRESH check (19:40), not a query every minute.
    assert morning[:2] == ['19:40:00', '20:10:00']


def test_late_trigger_never_counts_tomorrow_and_reports_the_miss():
    fake = Fake(at(23, 29, 55))
    morning_done(fake)
    fake.on_send = lambda f, wf, inputs: f.sleep(10)
    runs = fake.chain()
    assert runs[-1]['state'] == 'unfinished' and runs[-1]['slots'] == ['evening']
    assert fake.now() <= at(0, 0, 1, day=18)
    assert all(k.endswith(DAY + ':evening') for k in fake.budget)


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


def test_too_early_too_late_holiday():
    for start, state in (((5, 59), 'too_early'), ((23, 30), 'too_late')):
        fake = Fake(at(*start))
        assert fake.run() == {'state': state} and fake.reads == []
    assert Fake(at(9, 0), session=False).run()['state'] == 'closed'


def test_calendar_is_checked_again_right_before_a_dispatch():
    fake = Fake(at(9, 0))
    fake.session = lambda day: fake.now() < at(11, 0)  # Marked closed while we slept.
    assert fake.chain()[-1]['state'] == 'closed'
    assert fake.workers() == []


def test_older_slot_still_gets_its_last_chance_when_the_run_id_is_unknown():
    # Codex review 2026-12-19: a REFRESH-old cached result hid the finished evening run at
    # 23:23 and the morning slot missed 23:30.
    for status in (lambda run_id, env: None, lambda run_id, env: False):
        fake = Fake(at(23, 23))
        fake.finished_run = status

        def answer(f, wf, inputs):
            f.result(inputs['slot'], 'already_sent', delay=0)
            return None
        fake.on_send = answer
        original = fake.send
        fake.send = lambda wf, inputs, env, original=original: original(wf, inputs, env) and None
        out = fake.run()
        assert [w[1] for w in fake.workers()] == ['evening', 'morning']
        assert fake.workers()[1][0] < '23:30:00'
        assert out['state'] == 'done_for_today'


def test_no_dispatch_once_the_checks_ran_past_the_deadline():
    fake = Fake(at(23, 29, 58))
    morning_done(fake)
    fake.session = lambda day: fake.sleep(5) or True  # A slow (cold) database.
    out = fake.run()
    assert fake.workers() == [] and out['state'] == 'unfinished'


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


def test_no_database_reads_while_sleeping_to_the_slots():
    # Regression (2026-12-19): a lease renewal every minute kept Neon awake 17.5 h a day.
    fake = Fake(at(6, 0))
    fake.on_send = succeed
    fake.run_done = True
    runs = fake.chain()
    assert runs[-1]['state'] == 'done_for_today'
    relay_starts = [at(*map(int, s[0].split(':'))).timestamp() for s in fake.sent if s[1] == 'ranking-wake.yml']
    idle = [t for t in fake.reads if at(6, 1).timestamp() < t < at(11, 30).timestamp()
            or at(11, 31).timestamp() < t < at(19, 30).timestamp()]
    # Reads while waiting happen only when a relayed run starts, never during the sleep.
    assert all(t in relay_starts for t in idle)
    assert len(fake.reads) <= 8 * len(runs) + 12


def test_database_reads_are_rate_limited_while_a_worker_runs():
    fake = Fake(at(19, 30))
    morning_done(fake)
    fake.run_done = False  # Our run never finishes: we keep polling GitHub, not the database.
    fake.chain()
    window = [t for t in fake.reads if at(19, 31).timestamp() <= t < at(20, 30).timestamp()]
    assert len(window) <= 2 * (60 // (rw.REFRESH // 60)) + 4  # About one result check per REFRESH.


def test_a_finished_run_is_checked_right_away():
    fake = Fake(at(19, 30))
    morning_done(fake)
    fake.on_send = lambda f, wf, inputs: f.result('evening', 'top10_api_accepted', delay=0)
    fake.finished_run = lambda run_id, env: fake.now() >= at(19, 33)
    marked = []
    real_write = fake.write
    fake.write = lambda key, value: (marked.append((key, fake.now())), real_write(key, value))[1]
    real_claim = fake.claim
    fake.claim = lambda key, value: (marked.append((key, fake.now())), real_claim(key, value))[1]
    out = fake.run()
    assert out['state'] == 'done_for_today'
    done_at = [t for k, t in marked if k.endswith(':evening') and 'completed' in k]
    assert done_at and done_at[0] <= at(19, 34)  # Not a REFRESH later.
    assert len(fake.workers()) == 1
    assert out.get('ledger') == 'already' and fake.now() < at(20, 11)  # Then only the 20:10 ledger look.


def test_no_dispatch_when_the_reservation_ran_past_the_deadline():
    fake = Fake(at(23, 29, 58))
    morning_done(fake)
    slow_reserve = fake.reserve
    fake.reserve = lambda key, cap: fake.sleep(3) or slow_reserve(key, cap)
    out = fake.run()
    assert fake.workers() == [] and out['state'] == 'unfinished'


def test_dispatches_early_by_the_lead(monkeypatch):
    from app.services import ranking_diagnostics
    monkeypatch.setattr(ranking_diagnostics, 'EARLY_LEAD_MINUTES', 12)
    fake = Fake(at(10, 27))
    fake.on_send = succeed
    runs = fake.chain()
    assert runs[-1]['state'] == 'done_for_today'
    assert fake.workers() == [('11:18:00', 'morning'), ('19:18:00', 'evening')]
    assert all(s[2]['early'] == 'true' for s in fake.sent if s[1] == 'recommendations.yml')


def test_lead_stays_inside_the_worker_lease():
    from jobs.recommend import WORKER_TTL
    assert 0 < REAL_LEAD * 60 < WORKER_TTL - 60


def test_real_lead_keeps_evening_first_and_the_same_last_dispatch(monkeypatch):
    from app.services import ranking_diagnostics
    monkeypatch.setattr(ranking_diagnostics, 'EARLY_LEAD_MINUTES', REAL_LEAD)
    fake = Fake(at(18, 58))
    fake.on_send = lambda f, wf, inputs: f.result(inputs['slot'], 'failed')
    fake.run_done = True
    fake.run()
    # Morning keeps failing; the quiet window now sits before 19:18, evening still goes first.
    assert fake.workers()[:3] == [('18:58:00', 'morning'), ('19:18:00', 'evening'), ('19:18:00', 'morning')]
    late = [t for t, wf, _ in fake.sent if wf == 'recommendations.yml']
    assert max(late) < '23:30:00'


def test_starts_daily_at_1820_when_its_cron_has_not_run():
    fake = Fake(at(14, 41))
    fake.on_send = succeed
    fake.daily_ran = False
    morning_done(fake)
    runs = fake.chain()
    daily = [s for s in fake.sent if s[1] == 'daily.yml']
    assert daily == [('18:20:00', 'daily.yml', None)]
    assert fake.daily_asked[0] == ('18:20:00', at(18, 0).timestamp())
    assert fake.workers() == [('19:30:00', 'evening')]
    assert any(r.get('daily') == 'dispatched' for r in runs)
    # Nothing is read from the database just for the Daily check.
    assert at(18, 20).timestamp() not in fake.reads


@pytest.mark.parametrize('ran, outcome', [(True, 'already'), (None, 'unknown')])
def test_leaves_daily_alone_when_it_ran_or_github_is_unreadable(ran, outcome):
    fake = Fake(at(18, 0))
    fake.on_send = succeed
    fake.daily_ran = ran
    morning_done(fake)
    runs = fake.chain()
    assert not [s for s in fake.sent if s[1] == 'daily.yml']
    assert runs[-1].get('daily') == outcome


def test_daily_check_never_from_1905():
    fake = Fake(at(19, 5))
    fake.daily_ran = False
    morning_done(fake)
    fake.store[f'jobs:github_ranking_completed:{DAY}:evening'] = {'at': 0}
    fake.chain()
    assert fake.daily_asked == [] and not [s for s in fake.sent if s[1] == 'daily.yml']


def test_daily_dispatch_failure_does_not_touch_the_ranking():
    fake = Fake(at(18, 0))
    fake.daily_ran = False
    morning_done(fake)

    def flaky(f, wf, inputs):
        if wf == 'daily.yml':
            raise RuntimeError('http_500')
        succeed(f, wf, inputs)
    fake.on_send = flaky
    runs = fake.chain()
    assert fake.workers() == [('19:30:00', 'evening')]
    assert runs[-1]['state'] == 'done_for_today'
    assert any(r.get('daily') == 'dispatch_error' for r in runs)


def test_starts_spark_intraday_at_1350_when_its_cron_has_not_run():
    fake = Fake(at(12, 10))
    fake.on_send = succeed
    fake.intraday_ran = False
    morning_done(fake)
    runs = fake.chain()
    sent = [s for s in fake.sent if s[1] == 'spark-intraday.yml']
    assert sent == [('13:50:00', 'spark-intraday.yml', None)]
    assert fake.intraday_asked[0] == ('13:50:00', at(13, 45).timestamp())
    assert any(r.get('intraday') == 'dispatched' for r in runs)


@pytest.mark.parametrize('ran,outcome', [(True, 'already'), (None, 'unknown')])
def test_leaves_spark_intraday_alone_when_it_ran_or_github_is_unreadable(ran, outcome):
    fake = Fake(at(12, 10))
    fake.on_send = succeed
    fake.intraday_ran = ran
    morning_done(fake)
    runs = fake.chain()
    assert not [s for s in fake.sent if s[1] == 'spark-intraday.yml']
    assert any(r.get('intraday') == outcome for r in runs)


def test_spark_intraday_check_never_from_1430():
    fake = Fake(at(14, 41))
    fake.on_send = succeed
    fake.intraday_ran = False
    morning_done(fake)
    fake.chain()
    assert fake.intraday_asked == [] and not [s for s in fake.sent if s[1] == 'spark-intraday.yml']


def test_spark_intraday_not_started_when_the_github_read_ends_after_1430():
    fake = Fake(at(14, 29, 50))
    fake.on_send = succeed
    morning_done(fake)

    def slow(since, env):
        fake.t += 30          # The read itself takes 30 s and ends at 14:30:20.
        return False
    fake.intraday_since = slow
    runs = fake.chain()
    assert not [s for s in fake.sent if s[1] == 'spark-intraday.yml']
    assert any(r.get('intraday') == 'too_late' for r in runs)


def test_starts_ledger_check_at_2010_after_the_evening_push():
    fake = Fake(at(19, 10))
    fake.on_send = succeed
    morning_done(fake)
    fake.ledger_ran = False
    reads_before = []
    runs = fake.chain()
    sent = [s for s in fake.sent if s[1] == 'ledger-check.yml']
    assert sent == [('20:10:00', 'ledger-check.yml', None)]
    assert fake.ledger_asked[0] == ('20:10:00', at(20, 0).timestamp())
    assert any(r.get('ledger') == 'dispatched' for r in runs) and runs[-1]['state'] == 'done_for_today'
    # Waiting from the push to 20:10 is one sleep: no database reads in between.
    assert not [t for t in fake.reads if at(19, 45).timestamp() < t < at(20, 10).timestamp()]


@pytest.mark.parametrize('ran,outcome', [(True, 'already'), (None, 'unknown')])
def test_leaves_ledger_check_alone_when_it_ran_or_github_is_unreadable(ran, outcome):
    fake = Fake(at(19, 10))
    fake.on_send = succeed
    morning_done(fake)
    fake.ledger_ran = ran
    runs = fake.chain()
    assert not [s for s in fake.sent if s[1] == 'ledger-check.yml']
    assert any(r.get('ledger') == outcome for r in runs)


def test_ledger_check_never_from_2100():
    fake = Fake(at(21, 5))
    fake.on_send = succeed
    morning_done(fake)
    fake.ledger_ran = False
    fake.chain()
    assert fake.ledger_asked == [] and not [s for s in fake.sent if s[1] == 'ledger-check.yml']


def test_capped_unfinished_evening_does_not_poll_the_database_until_the_ledger_kick():
    """Codex P2: the evening slot used up its retries and never completed; waiting for 20:10 must
    still be one sleep, not a database look every few minutes."""
    fake = Fake(at(19, 10))
    morning_done(fake)
    fake.ledger_ran = False
    fake.on_send = lambda f, wf, inputs: None          # Runs never report a result.
    fake.run_done = True
    fake.budget[f'ranking:wake:dispatch:{DAY}:evening'] = rw.RETRY_CAP
    runs = fake.chain()
    assert [s for s in fake.sent if s[1] == 'ledger-check.yml'] == [('20:10:00', 'ledger-check.yml', None)]
    # The 20:01 watch-only kick is the one wake-up between the push and 20:10.
    assert not [t for t in fake.reads if at(19, 35).timestamp() < t < at(20, 10).timestamp()
                and t != at(20, 1).timestamp()]
    assert runs[-1]['state'] == 'unfinished'


def test_previous_session_check_runs_once_at_the_start_and_is_reported():
    fake = Fake(at(19, 10))
    fake.on_send = succeed
    morning_done(fake)
    calls = []
    def watch(today, now, **k):
        calls.append(now)
        return ['daily']
    out = rw.run({}, clock=fake.clock, sleep=fake.sleep, session=fake.session, read=fake.read,
                 write=fake.write, send=fake.send, finished_run=fake.finished_run, reserve=fake.reserve,
                 used=fake.used, claim=fake.claim, daily_since=fake.daily_since,
                 intraday_since=fake.intraday_since, ledger_since=fake.ledger_since, watch=watch)
    assert len(calls) == 1 and out['watch'] == ['daily']


def test_a_failing_previous_session_check_never_stops_the_pushes():
    fake = Fake(at(19, 10))
    fake.on_send = succeed
    morning_done(fake)
    def watch(*a, **k):
        raise RuntimeError('github down')
    out = rw.run({}, clock=fake.clock, sleep=fake.sleep, session=fake.session, read=fake.read,
                 write=fake.write, send=fake.send, finished_run=fake.finished_run, reserve=fake.reserve,
                 used=fake.used, claim=fake.claim, daily_since=fake.daily_since,
                 intraday_since=fake.intraday_since, ledger_since=fake.ledger_since, watch=watch)
    assert out['watch'] == 'error' and out['state'] == 'done_for_today'
    assert [s for s in fake.sent if s[1] == 'recommendations.yml']


def test_previous_session_check_waits_when_a_slot_dispatch_is_near():
    fake = Fake(at(19, 15))         # Evening dispatch soon: inside the quiet window.
    fake.on_send = succeed
    morning_done(fake)
    calls = []
    rw.run({}, clock=fake.clock, sleep=fake.sleep, session=fake.session, read=fake.read,
           write=fake.write, send=fake.send, finished_run=fake.finished_run, reserve=fake.reserve,
           used=fake.used, claim=fake.claim, daily_since=fake.daily_since,
           intraday_since=fake.intraday_since, ledger_since=fake.ledger_since,
           watch=lambda *a, **k: calls.append(1))
    assert calls == []


def _digest(fake):
    return [s for s in fake.sent if s[2] and s[2].get('watch_only')]


def test_starts_the_watch_only_report_at_1900_without_touching_the_database(monkeypatch):
    from app.services import ranking_diagnostics
    monkeypatch.setattr(ranking_diagnostics, 'EARLY_LEAD_MINUTES', 12)   # The real lead.
    fake = Fake(at(18, 30))
    fake.on_send = succeed
    morning_done(fake)
    fake.digest_ran = False
    runs = fake.chain()
    inputs = {'slot': 'auto', 'send': 'true', 'watch_only': 'true'}
    assert _digest(fake) == [('19:00:00', 'recommendations.yml', inputs),
                             ('19:22:00', 'recommendations.yml', inputs),
                             ('20:01:00', 'recommendations.yml', inputs)]
    assert all(any(r.get(k) == 'dispatched' for r in runs) for k in ('digest', 'digest_late', 'digest_final'))
    # The evening ranking dispatch still goes out at 19:18.
    assert [s[0] for s in fake.sent if (s[2] or {}).get('slot') == 'evening'][:1] == ['19:18:00']
    # Waiting for 19:00 and from 19:00 to 19:18 is sleep only: no database reads.
    assert not [t for t in fake.reads if at(18, 31).timestamp() < t < at(19, 18).timestamp()]


def test_first_watch_only_report_never_from_1903():
    fake = Fake(at(19, 3))
    fake.on_send = succeed
    morning_done(fake)
    fake.digest_ran = False
    runs = fake.chain()
    assert [d[0] for d in _digest(fake)] == ['19:22:00', '20:01:00']
    assert not any(r.get('digest') for r in runs)


def test_watch_only_report_dispatch_error_is_reported_not_retried():
    fake = Fake(at(18, 59))
    morning_done(fake)
    fake.digest_ran = False

    def boom(f, workflow, inputs):
        if inputs and inputs.get('watch_only'):
            raise RuntimeError('github down')
        succeed(f, workflow, inputs)
    fake.on_send = boom
    runs = fake.chain()
    assert any(r.get('digest') == 'dispatch_error' for r in runs)
    assert [d[0] for d in _digest(fake)] == ['19:00:00', '19:22:00', '20:01:00']   # One POST each.


def test_production_digest_reader_never_skips():
    assert rw.never_ran(0, {}) is False


def test_recommendations_workflow_watch_only_skips_the_build_and_has_its_own_queue():
    import yaml
    from pathlib import Path
    wf = yaml.safe_load(Path('.github/workflows/recommendations.yml').read_text())
    on = wf.get('on', wf.get(True))
    assert on['workflow_dispatch']['inputs']['watch_only']['default'] is False
    assert 'lighthouse-watch-digest' in wf['concurrency']['group']
    assert 'lighthouse-recommendations' in wf['concurrency']['group']
    steps = {s.get('name'): s for s in wf['jobs']['recommend']['steps']}
    assert 'inputs.watch_only' in steps['Build personal market recommendations']['if']
    assert 'watch_only' not in steps['Send daily watchlist report'].get('if', '')
