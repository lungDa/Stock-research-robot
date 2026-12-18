"""Start the 11:30 / 19:30 LINE ranking pushes on time.

GitHub's cron runs hours late or not at all around 11:30 and 19:30 Taipei
(2026-12-15..17: pushes arrived at 12:58-14:42 and 21:56-23:30, and one evening
push was never sent). This job is started by any earlier trigger of the day,
holds a database lease so only one copy waits, sleeps until the slot, then
dispatches ``recommendations.yml`` (slot=auto, send=true). It reads the result
that run stores and dispatches again every RETRY_EVERY until the slot is done,
the retry cap is used, or RETRY_UNTIL passes. One run waits at most RUN_MAX;
if the wait is longer it hands over to a fresh run of itself.

Duplicate sends are not possible from here: recommendations.yml keeps its own
worker lease and per-user outboxes, so an extra dispatch ends as already_sent.

Prints one JSON line with fixed codes and counts only (public logs).
Usage: python -m jobs.ranking_wake
"""
import json
import os
import time
from datetime import datetime, time as clock_time

from app.services.freshness import TAIPEI

SLOTS = (('morning', clock_time(11, 30)), ('evening', clock_time(19, 30)))
RETRY_UNTIL = clock_time(23, 30)   # recommendations.py catch-up window ends at 24:00.
RETRY_EVERY = 10 * 60              # Seconds between dispatches while a slot is not done.
RESULT_WAIT = 25 * 60              # recommendations.yml job timeout is 27 min.
RETRY_CAP = 10                     # Dispatches per slot and day, across all wake runs.
RUN_MAX = 5 * 3600 + 40 * 60       # Job allows 6 h; leave room for setup.
LEASE = 'ranking:wake'
LEASE_SECONDS = 180
TICK = 60                          # Lease renewal / polling interval.
SELF = 'ranking-wake.yml'
WORKER = 'recommendations.yml'
DONE = frozenset({'already_sent', 'closed', 'no_subscribers'})
SENT = frozenset({'top10_api_accepted', 'no_top10_message_accepted'})


def slot_done(record, since=None):
    """True when the stored GitHub result shows nothing is left for this slot."""
    if not isinstance(record, dict):
        return False
    if since is not None and not (isinstance(record.get('at'), (int, float)) and record['at'] >= since):
        return False
    diagnostic = record.get('diagnostic') or {}
    outcome = diagnostic.get('outcome')
    if outcome in DONE:
        return True
    return outcome in SENT and not diagnostic.get('four_build_failed')


def plan(now, session, done):
    """Next step for today: ('act', slot), ('wait', slot, at) or ('idle', reason).

    ``session(day)`` is True/False/None (None = calendar unknown: let the
    worker decide, it reports 'closed' on holidays). ``done(slot)`` is True
    when the stored result shows the slot is done or its retry cap is used.
    """
    if session(now.date()) is False:
        return ('idle', 'closed')
    for slot, start in SLOTS:
        begin = datetime.combine(now.date(), start, now.tzinfo)
        if now < begin:
            return ('wait', slot, begin)
        if now.time() < RETRY_UNTIL and not done(slot):
            return ('act', slot)
    return ('idle', 'done_for_today')


def dispatch(workflow, inputs, env):  # pragma: no cover - calls GitHub
    import requests
    token = env.get('GITHUB_TOKEN', '').strip()
    repo = env.get('GITHUB_REPOSITORY', '').strip()
    if not token or not repo:
        raise RuntimeError('not_configured')
    body = {'ref': 'main'}
    if inputs:
        body['inputs'] = inputs
    reply = requests.post(f'https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches',
                          json=body, timeout=(5, 15),
                          headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                                   'X-GitHub-Api-Version': '2022-11-28'})
    if reply.status_code != 204:
        raise RuntimeError(f'http_{reply.status_code}')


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
        acquire=None, renew=None, release=None, reserve=None, used=None):
    env = os.environ if env is None else env
    if read is None:
        from app.db import get as read
    if session is None:
        from app.services.trading_calendar import session as calendar_session
        session = lambda day: calendar_session(day, read)  # noqa: E731
    if acquire is None:
        from app.db import acquire_lease as acquire, renew_lease as renew, release_lease as release
    if reserve is None:
        from app.db import reserve_budget as reserve, budget_used as used
    from app.services.ranking_diagnostics import github_latest_key

    started = clock()
    owner = acquire(LEASE, LEASE_SECONDS)
    if not owner:
        return {'state': 'already_waiting'}
    dispatched = {}
    held = True

    def now():
        return datetime.fromtimestamp(clock(), TAIPEI)

    def record(slot):
        return read(github_latest_key(slot, now().date().isoformat()), None)

    def cap_key(slot):
        return f'ranking:wake:dispatch:{now().date().isoformat()}:{slot}'

    def finished(slot):
        return slot_done(record(slot)) or used(cap_key(slot)) >= RETRY_CAP

    def nap(seconds):
        """Sleep in TICKs, renewing the lease; False if the lease was lost."""
        end = clock() + seconds
        while clock() < end:
            sleep(min(TICK, end - clock()))
            if not renew(LEASE, owner, LEASE_SECONDS):
                return False
        return True

    try:
        while True:
            step = plan(now(), session, finished)
            if step[0] == 'idle':
                return {'state': step[1], 'dispatched': dispatched}
            left = RUN_MAX - (clock() - started)
            if step[0] == 'wait':
                wait = (step[2] - now()).total_seconds()
                if wait > left:
                    if not nap(max(0, left)):
                        held = False
                        return {'state': 'lease_lost', 'dispatched': dispatched}
                    release(LEASE, owner)  # Let the fresh run take the lease.
                    held = False
                    send_retrying(send, SELF, None, env, sleep)
                    return {'state': 'relayed', 'dispatched': dispatched}
                if not nap(wait):
                    held = False
                    return {'state': 'lease_lost', 'dispatched': dispatched}
                continue
            slot = step[1]
            if left < RESULT_WAIT:
                release(LEASE, owner)
                held = False
                send_retrying(send, SELF, None, env, sleep)
                return {'state': 'relayed', 'dispatched': dispatched}
            if not reserve(cap_key(slot), RETRY_CAP):
                continue  # Cap reached by another run: finished() now skips this slot.
            mark = clock()
            send_retrying(send, WORKER, {'slot': 'auto', 'send': 'true'}, env, sleep)
            dispatched[slot] = dispatched.get(slot, 0) + 1
            # Wait for this dispatch's result (or any newer run's), then pace the next try.
            while clock() - mark < RESULT_WAIT:
                if not nap(TICK):
                    held = False
                    return {'state': 'lease_lost', 'dispatched': dispatched}
                current = record(slot)
                if slot_done(current, since=mark):
                    break
                if isinstance(current, dict) and isinstance(current.get('at'), (int, float)) \
                        and current['at'] >= mark and clock() - mark >= RETRY_EVERY:
                    break  # Finished without success: try again.
            if not slot_done(record(slot)) and clock() - mark < RETRY_EVERY:
                if not nap(RETRY_EVERY - (clock() - mark)):
                    held = False
                    return {'state': 'lease_lost', 'dispatched': dispatched}
    finally:
        if held:
            release(LEASE, owner)


def main():  # pragma: no cover - entry point
    try:
        result = run()
    except Exception:  # Fixed codes only: no URLs, tokens or exception text.
        result = {'state': 'failed', 'error': 'exception'}
    print(json.dumps(result, sort_keys=True), flush=True)
    raise SystemExit(0 if result.get('state') in
                     ('already_waiting', 'closed', 'done_for_today', 'relayed') else 1)


if __name__ == '__main__':
    main()
