"""Start the 11:30 / 19:30 LINE ranking pushes on time.

GitHub's cron runs hours late or not at all around 11:30 and 19:30 Taipei
(2026-12-15..17: pushes arrived at 12:58-14:42 and 21:56-23:30, and one evening
push was never sent). This job is started by any earlier trigger of the day,
holds a database lease so only one copy waits, sleeps until the slot, then
dispatches ``recommendations.yml`` (slot=auto, send=true). It watches the result
that run stores and dispatches again every RETRY_EVERY until every started slot
is done, its retry cap is used, or RETRY_UNTIL passes. One run lasts at most
RUN_MAX; it hands over to a fresh run of itself early enough that the fresh run
is waiting before the next slot starts.

Duplicate sends are not possible from here: recommendations.yml keeps its own
worker lease and per-user outboxes, so an extra dispatch ends as already_sent.

Prints one JSON line with fixed codes and counts only (public logs).
Usage: python -m jobs.ranking_wake
"""
import json
import os
import time
from datetime import datetime, timezone, time as clock_time

from app.services.freshness import TAIPEI

SLOTS = (('morning', clock_time(11, 30)), ('evening', clock_time(19, 30)))
EARLIEST = clock_time(6, 0)        # Earlier triggers exit at once: no all-night waiting.
RETRY_UNTIL = clock_time(23, 30)   # recommend.py catch-up window ends at 24:00.
RETRY_EVERY = 10 * 60              # Seconds between dispatches while a slot is not done.
RESULT_WAIT = 30 * 60              # recommendations.yml job timeout is 27 min, plus queueing.
RETRY_CAP = 10                     # Worker dispatches covering one slot per day, across wake runs.
RUN_MAX = 5 * 3600 + 40 * 60       # Job allows 355 min; leave room for setup.
RELAY_AHEAD = 45 * 60              # Hand over this long before a slot, so the new run is ready.
LEASE = 'ranking:wake'
LEASE_SECONDS = 180
TICK = 60                          # Lease renewal / polling interval.
SELF = 'ranking-wake.yml'
WORKER = 'recommendations.yml'
DONE = frozenset({'already_sent', 'closed', 'no_subscribers'})
SENT = frozenset({'top10_api_accepted', 'no_top10_message_accepted'})
OK_STATES = frozenset({'already_waiting', 'too_early', 'closed', 'done_for_today', 'relayed'})


def slot_done(record, since=None):
    """True when a stored GitHub result shows nothing is left for this slot."""
    if not isinstance(record, dict):
        return False
    if since is not None and not (isinstance(record.get('at'), (int, float)) and record['at'] >= since):
        return False
    diagnostic = record.get('diagnostic') or {}
    outcome = diagnostic.get('outcome')
    if outcome in DONE:
        return True
    return outcome in SENT and not diagnostic.get('four_build_failed')


def plan(now, session, finished):
    """Next step: ('act', [slots]), ('wait', slot, at) or ('idle', reason).

    ``session(day)`` is True/False/None (None = calendar unknown: let the
    worker decide, it reports 'closed' on holidays). ``finished(slot)`` is True
    when the slot is done or its retry cap is used. Started slots that are not
    finished come first, evening before morning, like recommend.py's auto mode.
    """
    if session(now.date()) is False:
        return ('idle', 'closed')
    started = [slot for slot, start in SLOTS if now >= datetime.combine(now.date(), start, now.tzinfo)]
    pending = [slot for slot in reversed(started) if not finished(slot)]
    if pending and now.time() < RETRY_UNTIL:
        return ('act', pending)
    for slot, start in SLOTS:
        begin = datetime.combine(now.date(), start, now.tzinfo)
        if now < begin:
            return ('wait', slot, begin)
    return ('idle', 'done_for_today')


def next_start(now):
    """Start of the next slot later today, or None."""
    for _, start in SLOTS:
        begin = datetime.combine(now.date(), start, now.tzinfo)
        if now < begin:
            return begin
    return None


def _github(env):  # pragma: no cover - calls GitHub
    token = env.get('GITHUB_TOKEN', '').strip()
    repo = env.get('GITHUB_REPOSITORY', '').strip()
    if not token or not repo:
        raise RuntimeError('not_configured')
    return repo, {'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                  'X-GitHub-Api-Version': '2022-11-28'}


def dispatch(workflow, inputs, env):  # pragma: no cover - calls GitHub
    import requests
    repo, headers = _github(env)
    body = {'ref': 'main'}
    if inputs:
        body['inputs'] = inputs
    reply = requests.post(f'https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches',
                          json=body, timeout=(5, 15), headers=headers)
    if reply.status_code != 204:
        raise RuntimeError(f'http_{reply.status_code}')


def worker_runs_finished(since, env):  # pragma: no cover - calls GitHub
    """True when every worker run dispatched since ``since`` has completed;
    False while any is queued or running, or none is listed yet; None when
    GitHub cannot be read."""
    import requests
    try:
        repo, headers = _github(env)
        created = datetime.fromtimestamp(since - 30, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        reply = requests.get(f'https://api.github.com/repos/{repo}/actions/workflows/{WORKER}/runs',
                             params={'event': 'workflow_dispatch', 'branch': 'main', 'per_page': 10,
                                     'created': '>=' + created},
                             timeout=(5, 15), headers=headers)
        if reply.status_code != 200:
            return None
        runs = reply.json().get('workflow_runs') or []
    except Exception:
        return None
    return bool(runs) and all(r.get('status') == 'completed' for r in runs)


def send_retrying(send, workflow, inputs, env, sleep, tries=3):
    """Dispatch with bounded retries (5 s, 20 s); raises the last error."""
    for attempt in range(tries):
        try:
            return send(workflow, inputs, env)
        except Exception:
            if attempt == tries - 1:
                raise
            sleep(5 * 4 ** attempt)


def run(env=None, *, clock=time.time, sleep=time.sleep, session=None, read=None, send=dispatch,
        runs_finished=worker_runs_finished, acquire=None, renew=None, release=None,
        reserve=None, used=None, claim=None):
    env = os.environ if env is None else env

    def now():
        return datetime.fromtimestamp(clock(), TAIPEI)

    if now().time() < EARLIEST:
        return {'state': 'too_early'}
    if read is None:
        from app.db import get as read
    if session is None:
        from app.services.trading_calendar import session as calendar_session
        session = lambda day: calendar_session(day, read)  # noqa: E731
    if acquire is None:
        from app.db import acquire_lease as acquire, renew_lease as renew, release_lease as release
    if reserve is None:
        from app.db import reserve_budget as reserve, budget_used as used
    if claim is None:
        from app.db import claim
    from app.services.ranking_diagnostics import github_latest_key

    started = clock()
    owner = acquire(LEASE, LEASE_SECONDS)
    if not owner:
        return {'state': 'already_waiting'}
    held = True
    dispatched = {}
    dispatch_errors = 0

    def day():
        return now().date().isoformat()

    def done_key(slot):
        return f'ranking:wake:done:{day()}:{slot}'

    def cap_key(slot):
        return f'ranking:wake:dispatch:{day()}:{slot}'

    def latest(slot):
        return read(github_latest_key(slot, day()), None)

    def done(slot):
        """Sticky: a later failed run cannot overwrite a slot already seen done."""
        if read(done_key(slot), None):
            return True
        if slot_done(latest(slot)):
            claim(done_key(slot), {'at': clock()})
            return True
        return False

    def finished(slot):
        return done(slot) or used(cap_key(slot)) >= RETRY_CAP

    def left():
        return RUN_MAX - (clock() - started)

    def nap(seconds):
        """Sleep in TICKs, renewing the lease; False if the lease was lost."""
        end = clock() + seconds
        while clock() < end:
            sleep(min(TICK, end - clock()))
            if not renew(LEASE, owner, LEASE_SECONDS):
                return False
        return True

    def result(state, **extra):
        return {'state': state, 'dispatched': dispatched, 'dispatch_errors': dispatch_errors, **extra}

    def lost():
        nonlocal held
        held = False
        return result('lease_lost')

    def relay():
        nonlocal held
        release(LEASE, owner)  # Let the fresh run take the lease.
        held = False
        try:
            send_retrying(send, SELF, None, env, sleep)
        except Exception:
            return result('relay_failed')
        return result('relayed')

    try:
        while True:
            if not renew(LEASE, owner, LEASE_SECONDS):
                return lost()
            step = plan(now(), session, finished)
            if step[0] == 'idle':
                if step[1] == 'closed':
                    return result('closed')
                begun = [s for s, start in SLOTS if now().time() >= start]
                missing = [s for s in begun if not done(s)]
                return result('unfinished', slots=missing) if missing else result('done_for_today')
            if step[0] == 'wait':
                wait = (step[2] - now()).total_seconds()
                spare = left() - RELAY_AHEAD
                if wait > spare:
                    if spare > 0 and not nap(spare):
                        return lost()
                    return relay()
                if not nap(wait):
                    return lost()
                continue
            # A slot is due: dispatch first, even if this run must hand over right after.
            covered = [s for s in step[1] if reserve(cap_key(s), RETRY_CAP)]
            if not covered:
                continue  # Caps reached by another run: finished() now skips them.
            mark = clock()
            try:
                send_retrying(send, WORKER, {'slot': 'auto', 'send': 'true'}, env, sleep)
            except Exception:
                dispatch_errors += 1  # Cap stays used: a timed-out POST may still have started a run.
            else:
                for s in covered:
                    dispatched[s] = dispatched.get(s, 0) + 1
            upcoming = next_start(now())
            ended = False  # The worker finished without completing every covered slot.
            while clock() - mark < RESULT_WAIT:
                if left() < TICK * 3:
                    return relay()
                if not nap(TICK):
                    return lost()
                if all(done(s) for s in covered):
                    break
                if upcoming is not None and now() >= upcoming:
                    break  # The next slot starts now: plan again instead of waiting here.
                if not ended:
                    ended = any(isinstance(r, dict) and isinstance(r.get('at'), (int, float)) and r['at'] >= mark
                                for r in map(latest, covered)) or runs_finished(mark, env) is True
                if ended and clock() - mark >= RETRY_EVERY:
                    break
            if upcoming is not None and now() >= upcoming:
                continue
            if not all(done(s) for s in covered) and clock() - mark < RETRY_EVERY:
                pause = RETRY_EVERY - (clock() - mark)
                if upcoming is not None:
                    pause = min(pause, (upcoming - now()).total_seconds())
                if not nap(max(0, pause)):
                    return lost()
    finally:
        if held:
            release(LEASE, owner)


def main():  # pragma: no cover - entry point
    try:
        result = run()
    except Exception:  # Fixed codes only: no URLs, tokens or exception text.
        result = {'state': 'failed', 'error': 'exception'}
    print(json.dumps(result, sort_keys=True), flush=True)
    raise SystemExit(0 if result.get('state') in OK_STATES else 1)


if __name__ == '__main__':
    main()
