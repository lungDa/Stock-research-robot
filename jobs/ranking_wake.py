"""Start the 11:30 / 19:30 LINE ranking pushes on time.

GitHub's cron runs hours late or not at all around 11:30 and 19:30 Taipei
(2026-12-15..17: pushes arrived at 12:58-14:42 and 21:56-23:30, and one evening
push was never sent). This job is started by any earlier trigger of the day;
the workflow's concurrency group lets only one copy run at a time (others wait,
then start and exit in seconds). It sleeps until EARLY_LEAD_MINUTES
before the slot, then dispatches ``recommendations.yml`` for that one slot
(catch_up=true, send=true, early=true): the run builds Top 10 first, holds it
until 11:30 / 19:30, sends it, then builds and sends four-mode (2026-12-21:
building took 459 s, so a dispatch at the slot reached LINE at 11:38).
It follows that run and dispatches again every RETRY_EVERY until the slot is
complete, its retry cap is used, or RETRY_UNTIL passes. Work is for the day the
run started; a run never carries over into the next day. One run lasts at most
RUN_MAX and hands over to a fresh run of itself before that, at the latest
RELAY_AHEAD before a slot it cannot reach. The last dispatch per slot is kept in
the database, so a fresh run keeps the same pacing.

The database is touched only when the run starts, around a dispatch and when a
worker run ends (plus at most one result check per REFRESH while a slot is due,
every TICK in the last REFRESH before RETRY_UNTIL),
never while sleeping: a query every minute kept the free Neon database awake
17.5 hours a day and used up its compute allowance (2026-12-19).

Duplicate sends are not possible from here: recommendations.yml keeps its own
worker lease and per-user outboxes, so an extra dispatch ends as already_sent.

Prints one JSON line with fixed codes and counts only (public logs).
Usage: python -m jobs.ranking_wake
"""
import json
import os
import time
from datetime import datetime, timedelta, timezone, time as clock_time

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
REFRESH = 10 * 60                  # Longest gap between database checks of a due slot's result.
TICK = 60                          # Longest sleep between GitHub run-status checks.
SELF = 'ranking-wake.yml'
WORKER = 'recommendations.yml'
# daily.yml's own cron (18:17) ran hours late or not at all (2026-12-18..21): the 19:00 watch report
# and the 19:30 four-mode list then used quotes and corporate-action checks days old. Start it here
# once at DAILY_AT on session days unless a run since DAILY_SINCE already exists (a GitHub read, no
# database). From DAILY_LAST on it is left to the cron: too late for the 19:00 report, and the
# GitHub calls must not delay the 19:18 ranking dispatch.
DAILY = 'daily.yml'
DAILY_SINCE = clock_time(18, 0)
DAILY_AT = clock_time(18, 20)
DAILY_LAST = clock_time(19, 5)
# spark-intraday.yml's 13:50 cron fired 8+ hours late (2026-12-18..22), so the same session's
# 1-minute bars were fetched at night or not at all. Same pattern as Daily: once at INTRADAY_AT on
# session days, unless a run since INTRADAY_SINCE already got past its skip condition.
INTRADAY = 'spark-intraday.yml'
INTRADAY_SINCE = clock_time(13, 45)
INTRADAY_AT = clock_time(13, 50)
INTRADAY_LAST = clock_time(14, 30)
# ledger-check.yml (20:10 cron, signed ledger + entry-risk check) also ran hours late, so a bad
# ledger could go unseen until the next morning. After the evening push this run stays (sleeping,
# no database) until LEDGER_AT on session days and starts it once unless one ran since LEDGER_SINCE.
LEDGER = 'ledger-check.yml'
LEDGER_SINCE = clock_time(20, 0)
LEDGER_AT = clock_time(20, 10)
LEDGER_LAST = clock_time(21, 0)
# The 19:00 watchlist report runs inside recommendations.yml, whose 19:07 cron fired at 19:17 on
# 2026-12-23. Start a watch-only run (own concurrency group, no ranking build) at DIGEST_AT on
# session days. No "ran since" read: watch_digest's lease and per-user outbox make a second run
# end as already_sent, so a late cron cannot resend. DIGEST_LAST keeps it out of QUIET before the
# 19:18 evening dispatch. Quotes not in yet: the digest skips, see DIGEST_LATE_AT below.
DIGEST_AT = clock_time(19, 0)
DIGEST_LAST = clock_time(19, 3)
DIGEST_INPUTS = {'slot': 'auto', 'send': 'true', 'watch_only': 'true'}
# The report waits for today's Taiwan closes (jobs/watch_digest.py, until WAIT_UNTIL 20:00). TWSE's
# openapi ran past 19:40 on 2026-12-23/24, so the report also reads the dated official report the
# evening ranking build stores at about 19:19. Two more watch-only runs: one after that build has
# stored it, and one just after WAIT_UNTIL so the report always goes out the same evening.
DIGEST_LATE_AT = clock_time(19, 22)
DIGEST_LATE_LAST = clock_time(19, 30)
DIGEST_FINAL_AT = clock_time(20, 1)
DIGEST_FINAL_LAST = clock_time(20, 9)
WATCH_QUIET = 20 * 60              # No previous-session check this close to a slot's dispatch.
OK_STATES = frozenset({'too_early', 'too_late', 'closed', 'done_for_today', 'relayed'})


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


def daily_ran_since(since, env):  # pragma: no cover - calls GitHub
    """True when daily.yml has a run created at or after ``since`` (epoch seconds) that was not
    cancelled, False when it has none, None when GitHub cannot be read."""
    return workflow_ran_since(DAILY, since, env, ignore=('cancelled',))


def intraday_ran_since(since, env):  # pragma: no cover - calls GitHub
    """Like daily_ran_since for spark-intraday.yml. Its workflow_run wake-ups from unscheduled runs
    end as skipped and fetch nothing, so those do not count either."""
    return workflow_ran_since(INTRADAY, since, env, ignore=('cancelled', 'skipped'))


def ledger_ran_since(since, env):  # pragma: no cover - calls GitHub
    return workflow_ran_since(LEDGER, since, env, ignore=('cancelled',))


def never_ran(since, env):
    """The digest kick always dispatches: the report itself is idempotent."""
    return False


def workflow_ran_since(workflow, since, env, ignore):  # pragma: no cover - calls GitHub
    import requests
    try:
        repo, headers = _github(env)
        stamp = datetime.fromtimestamp(since, TAIPEI).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        reply = requests.get(f'https://api.github.com/repos/{repo}/actions/workflows/{workflow}/runs',
                             params={'created': '>=' + stamp, 'per_page': 20}, timeout=(5, 15), headers=headers)
        if reply.status_code != 200:
            return None
        runs = reply.json().get('workflow_runs') or []
        return any(r.get('conclusion') not in ignore for r in runs)
    except Exception:
        return None


def run(env=None, *, clock=time.time, sleep=time.sleep, session=None, read=None, write=None, send=dispatch,
        finished_run=run_finished, reserve=None, used=None, claim=None, daily_since=daily_ran_since,
        intraday_since=intraday_ran_since, ledger_since=ledger_ran_since, watch=None,
        digest_since=never_ran):
    env = os.environ if env is None else env

    def now():
        return datetime.fromtimestamp(clock(), TAIPEI)

    first = now()
    if first.time() < EARLIEST:
        return {'state': 'too_early'}
    if first.time() >= RETRY_UNTIL:
        return {'state': 'too_late'}  # Nothing may be dispatched any more: no database query.
    today = first.date()
    if read is None:
        from app.db import get as read, put as write, claim
    if session is None:
        from app.services.trading_calendar import session as calendar_session
        session = lambda day: calendar_session(day, read)  # noqa: E731
    if reserve is None:
        from app.db import reserve_budget as reserve, budget_used as used
    from app.services.ranking_diagnostics import github_completed_key, github_latest_key, slot_complete

    started = clock()
    state = {'relay_failed': False, 'daily': None, 'intraday': None, 'ledger': None, 'digest': None,
             'digest_late': None, 'digest_final': None}
    dispatched, errors = {}, {}
    iso = today.isoformat()

    def at(t):
        return datetime.combine(today, t, TAIPEI).timestamp()

    from app.services.ranking_diagnostics import EARLY_LEAD_MINUTES
    # Dispatch time; the run itself never sends before the slot time.
    start_of = {slot: at(t) - EARLY_LEAD_MINUTES * 60 for slot, t in SLOTS}
    retry_until = at(RETRY_UNTIL)
    day_end = datetime.combine(today + timedelta(days=1), clock_time(0), TAIPEI).timestamp()
    deadline = started + RUN_MAX - SPARE
    cache, stale, finished_ids, counts = {}, set(), set(), {}

    def stored(key, fresh_for=None):
        """Database value, read again only when marked stale or older than ``fresh_for``."""
        hit = cache.get(key)
        if hit is not None and key not in stale and (fresh_for is None or clock() - hit[1] < fresh_for):
            return hit[0]
        value = read(key, None)
        cache[key] = (value, clock())
        stale.discard(key)
        return value

    def keep(key, value):
        write(key, value)
        cache[key] = (value, clock())

    def worker_keys(slot):
        return github_completed_key(slot, iso), github_latest_key(slot, iso)

    def nap_until(target):
        """Plain sleep: nothing is read or written while waiting."""
        while True:
            remaining = target - clock()
            if remaining <= 0:
                return
            sleep(remaining)

    def refresh_every():
        # Near the last dispatch time a REFRESH-old answer could hide a finished newer slot and
        # cost the older slot its last chance, so look every TICK then (only while a slot is due).
        return TICK if clock() >= retry_until - REFRESH else REFRESH

    def complete(slot, fresh=False):
        done_key, latest_key = worker_keys(slot)
        if fresh:
            stale.update((done_key, latest_key))
        done = stored(done_key, refresh_every())
        if done:
            cache[done_key] = (done, float('inf'))  # First write wins: never read again.
            return True
        record = stored(latest_key, refresh_every())
        if isinstance(record, dict) and slot_complete(record.get('diagnostic')):
            value = {'at': clock(), **record['diagnostic']}
            claim(done_key, value)
            cache[done_key] = (value, float('inf'))
            return True
        return False

    def spent(slot):
        if slot not in counts:
            counts[slot] = used(cap_key(slot))
        return counts[slot]

    def closed_today():
        if 'session' not in state:
            state['session'] = session(today)
        return state['session'] is False

    def last_key(slot):
        return f'ranking:wake:last:{iso}:{slot}'

    def cap_key(slot):
        return f'ranking:wake:dispatch:{iso}:{slot}'

    def last_run(slot):
        """(dispatch time, still running?) of this slot's last dispatch, or None."""
        last = stored(last_key(slot))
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
            done = finished_run(last['run_id'], env) is True
            if done and last['run_id'] not in finished_ids:
                finished_ids.add(last['run_id'])
                stale.update(worker_keys(slot))  # Its result was just written: look once.
            return mark, not done
        record = stored(github_latest_key(slot, iso), refresh_every())
        if isinstance(record, dict) and isinstance(record.get('at'), (int, float)) and record['at'] >= mark:
            return mark, False
        return mark, True

    def ready_at(slot):
        """When this slot may be dispatched again (<= now: at once)."""
        last = stored(last_key(slot))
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
        daily = {k: state[k] for k in ('daily', 'intraday', 'digest', 'digest_late', 'digest_final', 'ledger', 'watch') if state.get(k) is not None}
        return {'state': name, 'dispatched': dispatched, 'dispatch_errors': errors, **daily, **extra}

    daily_at, daily_last = at(DAILY_AT), at(DAILY_LAST)
    # name -> (workflow, start, last, "ran since" reader, since, dispatch inputs)
    kicks = {'daily': (DAILY, daily_at, daily_last, daily_since, at(DAILY_SINCE), None),
             'intraday': (INTRADAY, at(INTRADAY_AT), at(INTRADAY_LAST), intraday_since, at(INTRADAY_SINCE), None),
             'digest': (WORKER, at(DIGEST_AT), at(DIGEST_LAST), digest_since, at(DIGEST_AT), DIGEST_INPUTS),
             'digest_late': (WORKER, at(DIGEST_LATE_AT), at(DIGEST_LATE_LAST), digest_since,
                             at(DIGEST_LATE_AT), DIGEST_INPUTS),
             'digest_final': (WORKER, at(DIGEST_FINAL_AT), at(DIGEST_FINAL_LAST), digest_since,
                              at(DIGEST_FINAL_AT), DIGEST_INPUTS),
             'ledger': (LEDGER, at(LEDGER_AT), at(LEDGER_LAST), ledger_since, at(LEDGER_SINCE), None)}

    def start_kick(name):
        """Once per run, inside [start, last): no database access."""
        workflow, _, last, ran_since, since, inputs = kicks[name]
        ran = ran_since(since, env)
        if ran is False and clock() >= last:
            state[name] = 'too_late'   # The read took us past the window: do not start it now.
            return
        if ran is None:
            state[name] = 'unknown'   # Cannot tell: a second run would only cost minutes, but stay quiet.
        elif ran:
            state[name] = 'already'
        else:
            try:
                send(workflow, inputs, env)
                state[name] = 'dispatched'
            except Exception:
                state[name] = 'dispatch_error'

    def finish():
        begun = [s for s, _ in SLOTS if clock() >= start_of[s] and not closed_today()]
        missing = [s for s in begun if not complete(s, fresh=True)]
        return result('unfinished', slots=missing) if missing else result('done_for_today')

    def start_worker(slot):
        """One POST for one slot (the main loop paces retries, so a later slot is never
        held up here). Returns None to go on, or a result to stop with."""
        if complete(slot, fresh=True):
            return None  # A run started elsewhere (e.g. GitHub's own cron) already finished it.
        state['session'] = session(today)  # The calendar may have changed since the run started.
        if state['session'] is False:
            return result('closed')
        if clock() >= min(retry_until, day_end):
            return None  # The checks above took us past the last dispatch time.
        if not reserve(cap_key(slot), RETRY_CAP):
            counts[slot] = RETRY_CAP
            return None
        counts[slot] = spent(slot) + 1
        if clock() >= min(retry_until, day_end):
            return None  # The reservation itself took us past the last dispatch time.
        mark, run_id = clock(), None
        try:
            run_id = send(WORKER, {'slot': slot, 'catch_up': 'true', 'send': 'true', 'early': 'true'}, env)
            accepted = True
        except PermanentDispatchError:
            errors[slot] = errors.get(slot, 0) + 1
            return result('dispatch_refused', slot=slot)  # Settings problem: retrying cannot help.
        except UncertainDispatchError:
            accepted = None   # Maybe started: never re-POST at once.
        except Exception:
            accepted = False  # GitHub did not take it: try again shortly.
        keep(last_key(slot), {'at': mark, 'run_id': run_id, 'accepted': accepted})
        if accepted:
            dispatched[slot] = dispatched.get(slot, 0) + 1
        else:
            errors[slot] = errors.get(slot, 0) + 1
        return None

    def relay():
        # The fresh run waits in the concurrency group and starts once this run exits.
        try:
            send(SELF, None, env)
            return result('relayed')
        except Exception:
            if state['relay_failed']:
                return result('relay_failed')
        state['relay_failed'] = True     # Keep going; try once more near the end of this run.
        return None

    # Item 15: once a day, check the previous session's scheduled work (GitHub reads plus a few
    # database reads and one write, only at the start of a run; see jobs/schedule_watch.py).
    if watch is None:
        from jobs.schedule_watch import check_previous as watch
    # Up to a minute of GitHub reads: never from WATCH_QUIET before a slot's dispatch until
    # WATCH_QUIET after it, so a dispatch (or a late wake's catch-up) is never held up.
    if not any(abs(start_of[s] - clock()) < WATCH_QUIET for s, _ in SLOTS):
        try:
            state['watch'] = watch(today, clock(), session=session, read=read, claim=claim, write=write, env=env)
        except Exception:
            state['watch'] = 'error'
    if closed_today():
        return result('closed')
    while True:
        moment = clock()
        if moment >= day_end:
            return finish()
        # Evening before morning, like recommend.py's auto mode after 19:30.
        due = [s for s, _ in reversed(SLOTS) if moment >= start_of[s] and not complete(s)]
        open_slots = [s for s in due if moment < retry_until and spent(s) < RETRY_CAP]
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
            last = stored(last_key(slot))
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
        # A side dispatch still ahead today keeps this run (asleep) until its time.
        kick_ahead = any(state[k] is None and moment < last for k, (_, _, last, *_) in kicks.items())
        if not open_slots and not upcoming and not watching and not kick_ahead:
            return finish()
        # Side dispatches (Daily, intraday bars) only once no ranking dispatch is due right now.
        kick = next((k for k, (_, begin, last, *_) in kicks.items()
                     if state[k] is None and begin <= moment < last), None)
        if kick:
            start_kick(kick)
            continue
        if wake or (not upcoming and (open_slots or watching)):
            target = min(wake + upcoming + [moment + TICK])
        elif upcoming:
            target = upcoming[0]
        else:
            target = day_end   # Only a side dispatch is ahead: sleep straight to it (below).
        for k, (_, begin, *_) in kicks.items():
            if state[k] is None and moment < begin:
                target = min(target, begin)
        handover = None
        if upcoming and upcoming[0] > deadline:
            # A slot this run cannot reach: hand over in time, whatever else is going on.
            handover = deadline if state['relay_failed'] else max(moment, min(upcoming[0] - RELAY_AHEAD,
                                                                               deadline))
        elif target > deadline:
            handover = deadline
        if handover is not None and handover <= target:
            nap_until(handover)
            stop = relay()
            if stop is not None:
                return stop
            continue
        nap_until(target)


def main():  # pragma: no cover - entry point
    try:
        result = run()
    except Exception:  # Fixed codes only: no URLs, tokens or exception text.
        result = {'state': 'failed', 'error': 'exception'}
    print(json.dumps(result, sort_keys=True), flush=True)
    raise SystemExit(0 if result.get('state') in OK_STATES else 1)


if __name__ == '__main__':
    main()
