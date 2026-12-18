"""Start the 11:30 / 19:30 LINE ranking pushes on time.

GitHub's cron runs hours late or not at all around 11:30 and 19:30 Taipei
(2026-12-15..17: pushes arrived at 12:58-14:42 and 21:56-23:30, and one evening
push was never sent). This job is started by any earlier trigger of the day,
holds a database lease so only one copy waits, sleeps until the slot, then
dispatches ``recommendations.yml`` for that one slot (catch_up=true, send=true).
It follows that run and dispatches again every RETRY_EVERY until the slot is
complete, its retry cap is used, or RETRY_UNTIL passes. Work is for the day the
run started; a run never carries over into the next day. One run lasts at most
RUN_MAX and hands over to a fresh run of itself before that, at the latest
RELAY_AHEAD before a slot it cannot reach. The last dispatch per slot is kept in
the database, so a fresh run keeps the same pacing.

Duplicate sends are not possible from here: recommendations.yml keeps its own
worker lease and per-user outboxes, so an extra dispatch ends as already_sent.

Prints one JSON line with fixed codes and counts only (public logs).
Usage: python -m jobs.ranking_wake
"""
import json
import os
import time
from datetime import datetime, timedelta, time as clock_time

from app.services.freshness import TAIPEI

SLOTS = (('morning', clock_time(11, 30)), ('evening', clock_time(19, 30)))
EARLIEST = clock_time(6, 0)        # Earlier triggers exit at once: no all-night waiting.
RETRY_UNTIL = clock_time(23, 30)   # Last dispatch; recommend.py catch-up window ends at 24:00.
RETRY_EVERY = 10 * 60              # Seconds between dispatches for a slot that is not complete.
RESULT_WAIT = 30 * 60              # Longest wait for one run (job timeout 27 min plus queueing).
RETRY_CAP = 10                     # Worker dispatch requests (POSTs) per slot and day, across wake runs.
FAILED_POST_RETRY = 60             # A POST GitHub clearly did not take is retried after this.
RUN_MAX = 5 * 3600 + 40 * 60       # Job allows 355 min; leave room for setup.
SPARE = 3 * 60                     # Hand over this long before RUN_MAX.
QUIET = 15 * 60                    # No retry this close to the next slot: runs share one queue.
RELAY_AHEAD = 45 * 60              # A slot this run cannot reach: hand over at least this early.
LEASE = 'ranking:wake'
LEASE_SECONDS = 180
TICK = 60                          # Longest sleep between lease renewals / checks.
SELF = 'ranking-wake.yml'
WORKER = 'recommendations.yml'
OK_STATES = frozenset({'already_waiting', 'too_early', 'closed', 'done_for_today', 'relayed', 'handed_over'})


class PermanentDispatchError(RuntimeError):
    """GitHub refused the request itself (auth, missing workflow, bad input)."""


class UncertainDispatchError(RuntimeError):
    """No answer: GitHub may have started the run anyway."""


def _github(env):  # pragma: no cover - calls GitHub
    token = env.get('GITHUB_TOKEN', '').strip()
    repo = env.get('GITHUB_REPOSITORY', '').strip()
    if not token or not repo:
        raise PermanentDispatchError('not_configured')
    return repo, {'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                  'X-GitHub-Api-Version': '2022-11-28'}


def dispatch(workflow, inputs, env):  # pragma: no cover - calls GitHub
    """POST one workflow_dispatch; returns the new run id when GitHub reports it."""
    import requests
    repo, headers = _github(env)
    body = {'ref': 'main', 'return_run_details': True}
    if inputs:
        body['inputs'] = inputs
    try:
        reply = requests.post(f'https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches',
                              json=body, timeout=(5, 15), headers=headers)
    except requests.exceptions.ConnectTimeout:
        raise RuntimeError('connect_timeout') from None   # Never reached GitHub.
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
        raise UncertainDispatchError('no_reply') from None   # The request may have arrived.
    if reply.status_code in (401, 403, 404, 422):
        raise PermanentDispatchError(f'http_{reply.status_code}')
    if reply.status_code not in (200, 204):
        raise RuntimeError(f'http_{reply.status_code}')
    try:
        data = reply.json() if reply.status_code == 200 else {}
    except ValueError:
        data = {}
    run_id = data.get('workflow_run_id') or data.get('run_id') or data.get('id')
    return run_id if type(run_id) is int else None


def run_finished(run_id, env):  # pragma: no cover - calls GitHub
    """True/False for a known run; None when GitHub cannot be read."""
    import requests
    try:
        repo, headers = _github(env)
        reply = requests.get(f'https://api.github.com/repos/{repo}/actions/runs/{int(run_id)}',
                             timeout=(5, 15), headers=headers)
        if reply.status_code != 200:
            return None
        return reply.json().get('status') == 'completed'
    except Exception:
        return None


def run(env=None, *, clock=time.time, sleep=time.sleep, session=None, read=None, write=None, send=dispatch,
        finished_run=run_finished, acquire=None, renew=None, release=None, reserve=None, used=None,
        claim=None):
    env = os.environ if env is None else env

    def now():
        return datetime.fromtimestamp(clock(), TAIPEI)

    first = now()
    if first.time() < EARLIEST:
        return {'state': 'too_early'}
    today = first.date()
    if read is None:
        from app.db import get as read, put as write, claim
    if session is None:
        from app.services.trading_calendar import session as calendar_session
        session = lambda day: calendar_session(day, read)  # noqa: E731
    if acquire is None:
        from app.db import acquire_lease as acquire, renew_lease as renew, release_lease as release
    if reserve is None:
        from app.db import reserve_budget as reserve, budget_used as used
    from app.services.ranking_diagnostics import github_completed_key, github_latest_key, slot_complete

    started = clock()
    owner = acquire(LEASE, LEASE_SECONDS)
    if not owner:
        return {'state': 'already_waiting'}
    state = {'owner': owner, 'relay_failed': False}
    dispatched, errors = {}, {}
    iso = today.isoformat()

    def at(t):
        return datetime.combine(today, t, TAIPEI).timestamp()

    start_of = {slot: at(t) for slot, t in SLOTS}
    retry_until = at(RETRY_UNTIL)
    day_end = datetime.combine(today + timedelta(days=1), clock_time(0), TAIPEI).timestamp()
    deadline = started + RUN_MAX - SPARE

    def renewed():
        return bool(state['owner']) and renew(LEASE, state['owner'], LEASE_SECONDS)

    def nap_until(target):
        """Sleep to ``target`` in TICKs, renewing the lease; False if it was lost."""
        while True:
            remaining = target - clock()
            if remaining <= 0:
                return True
            sleep(min(TICK, remaining))
            if not renewed():
                return False

    def complete(slot):
        if read(github_completed_key(slot, iso), None):
            return True
        record = read(github_latest_key(slot, iso), None)
        if isinstance(record, dict) and slot_complete(record.get('diagnostic')):
            claim(github_completed_key(slot, iso), {'at': clock(), **record['diagnostic']})
            return True
        return False

    def last_key(slot):
        return f'ranking:wake:last:{iso}:{slot}'

    def cap_key(slot):
        return f'ranking:wake:dispatch:{iso}:{slot}'

    def last_run(slot):
        """(dispatch time, still running?) of this slot's last dispatch, or None."""
        last = read(last_key(slot), None)
        if not isinstance(last, dict) or not isinstance(last.get('at'), (int, float)):
            return None
        mark = last['at']
        if last.get('accepted') is False or clock() >= mark + RESULT_WAIT:
            return mark, False
        if last.get('accepted') is None:
            return mark, clock() < mark + RETRY_EVERY
        if type(last.get('run_id')) is int:
            # Our own run's status decides; another run's failure says nothing about it.
            # Unknown status: keep waiting (at most RESULT_WAIT).
            return mark, finished_run(last['run_id'], env) is not True
        record = read(github_latest_key(slot, iso), None)
        if isinstance(record, dict) and isinstance(record.get('at'), (int, float)) and record['at'] >= mark:
            return mark, False
        return mark, True

    def ready_at(slot):
        """When this slot may be dispatched again (<= now: at once)."""
        last = read(last_key(slot), None)
        if isinstance(last, dict) and isinstance(last.get('at'), (int, float)):
            if last.get('accepted') is False:
                return last['at'] + FAILED_POST_RETRY
            if last.get('accepted') is None and not complete(slot):
                # No reply: a duplicate run would only end as already_sent, so retry at the normal pace.
                return last['at'] + RETRY_EVERY
        info = last_run(slot)
        if info is None:
            return 0
        mark, running = info
        return mark + (RESULT_WAIT if running else RETRY_EVERY)

    def result(name, **extra):
        return {'state': name, 'dispatched': dispatched, 'dispatch_errors': errors, **extra}

    def finish():
        begun = [s for s, _ in SLOTS if clock() >= start_of[s] and session(today) is not False]
        missing = [s for s in begun if not complete(s)]
        return result('unfinished', slots=missing) if missing else result('done_for_today')

    def lost():
        state['owner'] = None
        return result('lease_lost')

    def start_worker(slot):
        """One POST for one slot (the main loop paces retries, so a later slot is never
        held up here). Returns None to go on, or a result to stop with."""
        if not renewed():
            return lost()  # Another waiter may hold the lease now: never dispatch for it.
        if not reserve(cap_key(slot), RETRY_CAP):
            return None
        mark, run_id = clock(), None
        try:
            run_id = send(WORKER, {'slot': slot, 'catch_up': 'true', 'send': 'true'}, env)
            accepted = True
        except PermanentDispatchError:
            errors[slot] = errors.get(slot, 0) + 1
            return result('dispatch_refused', slot=slot)  # Settings problem: retrying cannot help.
        except UncertainDispatchError:
            accepted = None   # Maybe started: never re-POST at once.
        except Exception:
            accepted = False  # GitHub did not take it: try again shortly.
        write(last_key(slot), {'at': mark, 'run_id': run_id, 'accepted': accepted})
        if accepted:
            dispatched[slot] = dispatched.get(slot, 0) + 1
        else:
            errors[slot] = errors.get(slot, 0) + 1
        return None

    def relay():
        release(LEASE, state['owner'])  # Let the fresh run take the lease.
        state['owner'] = None
        try:
            send(SELF, None, env)
            return result('relayed')
        except Exception:
            if state['relay_failed']:
                return result('relay_failed')
        state['owner'] = acquire(LEASE, LEASE_SECONDS)
        if not state['owner']:
            return result('handed_over')  # Another waiter took over in the meantime.
        state['relay_failed'] = True     # Keep going; try once more near the end of this run.
        return None

    try:
        while True:
            if not renewed():
                return lost()
            moment = clock()
            if moment >= day_end:
                return finish()
            if session(today) is False:
                return result('closed')
            # Evening before morning, like recommend.py's auto mode after 19:30.
            due = [s for s, _ in reversed(SLOTS) if moment >= start_of[s] and not complete(s)]
            open_slots = [s for s in due if moment < retry_until and used(cap_key(s)) < RETRY_CAP]
            upcoming = [start_of[s] for s, _ in SLOTS if start_of[s] > moment]
            if upcoming and upcoming[0] - moment < QUIET:
                # recommendations.yml runs one at a time: a retry started now could hold up the
                # next slot's run. Retry again right after that slot has been dispatched.
                open_slots = []
            wake = []
            acted = False
            for slot in (due if open_slots else []):  # Newest first; a capped slot can still block.
                if slot in open_slots:
                    when = ready_at(slot)
                    if when <= clock():
                        stop = start_worker(slot)
                        if stop is not None:
                            return stop
                        acted = True
                        break
                    wake.append(when)
                last = read(last_key(slot), None)
                retrying = slot in open_slots and isinstance(last, dict) and last.get('accepted') is False
                if retrying or (last_run(slot) or (0, False))[1]:
                    # Its run is queued/running, or its POST is retried in a minute. recommendations.yml
                    # keeps one pending run and replaces it with a newer one, so an older slot's dispatch
                    # now could cancel or delay it. The older slot goes after this one's run ends.
                    wake.append(moment + TICK)  # Check again soon, whatever the newer slot's cap.
                    break
            if acted:
                continue
            # No more dispatches for these, but a run already started may still complete them.
            watching = any((last_run(s) or (0, False))[1] for s in due if s not in open_slots)
            if watching:
                wake.append(min(moment + TICK, day_end))
            if not open_slots and not upcoming and not watching:
                return finish()
            target = min(wake + upcoming + [moment + TICK]) if wake or not upcoming else upcoming[0]
            handover = None
            if upcoming and upcoming[0] > deadline:
                # A slot this run cannot reach: hand over in time, whatever else is going on.
                handover = deadline if state['relay_failed'] else max(moment, min(upcoming[0] - RELAY_AHEAD,
                                                                                   deadline))
            elif target > deadline:
                handover = deadline
            if handover is not None and handover <= target:
                if not nap_until(handover):
                    return lost()
                stop = relay()
                if stop is not None:
                    return stop
                continue
            if not nap_until(target):
                return lost()
    finally:
        if state['owner']:
            release(LEASE, state['owner'])


def main():  # pragma: no cover - entry point
    try:
        result = run()
    except Exception:  # Fixed codes only: no URLs, tokens or exception text.
        result = {'state': 'failed', 'error': 'exception'}
    print(json.dumps(result, sort_keys=True), flush=True)
    raise SystemExit(0 if result.get('state') in OK_STATES else 1)


if __name__ == '__main__':
    main()
