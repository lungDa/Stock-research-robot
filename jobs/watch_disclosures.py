"""Fetch official material news and insider transfer filings; push watchlist matches to LINE.

Runs all day, including after the close and on weekends, because notices are
filed outside trading hours. The first COMPLETE answer of each feed only
records a baseline, so turning this on never floods anyone with old notices.
Logs counts and exception class names only, never subscriber ids or message text
(the repository and its Actions logs are public).

GitHub's cron fires this workflow only a few times a day, so ``--loop`` keeps
one run polling every 15 minutes for about 5 h 10 min and then dispatches the
workflow again (self-relay). A DB lease keeps a single loop alive; late
scheduled runs see it and exit at once, and they restart the chain if it broke.
"""
import os
import time

from app.db import acquire_lease, init_db, release_lease, renew_lease
from app.services import disclosures, source_health
from app.services.accounts import can_use_personal
from app.services.watchlist import subscribed, watches

QUOTA_RESERVE = 25
WORKER_LEASE = 20 * 60  # Four feeds with retries can take ~10 min before LINE sends start.


class LeaseLost(RuntimeError):
    pass


def recipients():
    return {u: set(watches(u)) for u in subscribed() if can_use_personal(u)}


WORKER_KEY = "disclosures:worker"


def run(*, dry_run=False, loader=None, push=None, quota=None):
    init_db()
    owner = acquire_lease(WORKER_KEY, WORKER_LEASE)
    if not owner:
        return {"status": "busy"}
    try:
        return _run_owned(owner, dry_run=dry_run, loader=loader, push=push, quota=quota)
    finally:
        try:
            release_lease(WORKER_KEY, owner)
        except Exception:
            pass  # It lapses on its own.


def _run_owned(owner, *, dry_run, loader, push, quota):
    # Renewed before every feed and before LINE sends: a worker that lost its lease writes nothing more.
    def keep():
        if not renew_lease(WORKER_KEY, owner, WORKER_LEASE):
            raise LeaseLost()
    audience = {} if dry_run else recipients()
    feeds, errors, fresh = {}, 0, 0
    for (kind, market) in disclosures.FEEDS:
        keep()
        state = disclosures.feed_state(kind, market)
        try:
            events, complete = disclosures.fetch(kind, market, loader)
        except Exception as exc:
            errors += 1
            if not dry_run:
                keep()
                disclosures.save_state(kind, market, last_error_at=time.time(), last_error=type(exc).__name__)
                source_health.record(f"disclosures:{kind}:{market}", "fail", type(exc).__name__)
            feeds[f"{kind}:{market}"] = {"status": "error", "error": type(exc).__name__}
            continue
        if dry_run:  # preview: read only, nothing stored or queued
            feeds[f"{kind}:{market}"] = {"status": "preview", "events": len(events), "complete": complete}
            continue
        baseline = not state.get("baselined")
        if baseline and not complete:
            # A partial first answer would make the rest look new next time.
            source_health.record(f"disclosures:{kind}:{market}", "partial")
            feeds[f"{kind}:{market}"] = {"status": "waiting_complete_baseline", "events": len(events)}
            continue
        keep()  # The fetch may have taken minutes.
        new_ids = disclosures.ingest(events, audience, baseline=baseline)
        fresh += len(new_ids)
        disclosures.save_state(kind, market, baselined=True, last_success_at=time.time(),
                               last_count=len(events), complete=complete)
        source_health.record(f"disclosures:{kind}:{market}", "ok" if complete else "partial")
        feeds[f"{kind}:{market}"] = {"status": "baseline" if baseline else "ok", "events": len(events),
                                     "new": len(new_ids), "complete": complete}
    delivery = {"sent": 0, "failed": 0}
    if not dry_run:
        keep()
        if push is None:
            from app.channels.line import push_payload as line_push, quota as line_quota
            push, quota = line_push, (quota or line_quota)
        # Keep LINE quota for the scheduled ranking and watchlist reports.
        delivery = disclosures.send_pending(
            push, (quota() if quota else 1000) - QUOTA_RESERVE,
            allowed=lambda user, symbol: symbol in audience.get(user, ()), before_page=keep)
    result = {"status": "partial" if errors or delivery.get("failed") else "finished",
              "feeds": feeds, "new_or_revised": fresh, **delivery}
    print(result)
    return result


LOOP_KEY = "disclosures:loop"
TEST_LOOP_KEY = "disclosures:loop:branch"  # Branch test runs never block the main chain.
LOOP_LEASE = 30 * 60               # Renewed at every pass and while waiting.
SAFE_UNCONFIRMED = LOOP_LEASE - 5 * 60  # Without a confirmed renewal this long, stop polling.
INTERVAL = 15 * 60
OFFSET = 7 * 60                    # Passes at :07, :22, :37, :52.
LOOP_SECONDS = 5 * 3600 + 10 * 60  # The step allows 350 min: 40 min left for the last pass and hand-over.
HANDOFF_WAIT = LOOP_LEASE + 5 * 60  # A hand-over run waits this long for a lease the old run failed to release.
STALE = 3 * 3600                   # A feed without success this long fails the run.
BAD_STREAK = 4                     # Consecutive passes with a crash or failed LINE sends (1 h) fail the run.
SELF = "disclosures.yml"


def next_slot(now):
    return ((int(now) - OFFSET) // INTERVAL + 1) * INTERVAL + OFFSET


def stale_feeds(now, state=None):
    state = state or disclosures.feed_state
    out = []
    for (kind, market) in disclosures.FEEDS:
        last = state(kind, market).get("last_success_at")
        if not isinstance(last, (int, float)) or now - last > STALE:
            out.append(f"{kind}:{market}")
    return out


def maintenance_on():
    from app.db import get
    value = get("system:maintenance", {})
    if not isinstance(value, dict):
        raise ValueError("invalid maintenance state")
    return value.get("enabled") is True


class DispatchError(RuntimeError):
    def __init__(self, status):
        super().__init__(f"http_{status}")
        self.status = status


def dispatch(workflow, env):  # pragma: no cover - calls GitHub
    import requests
    token = env.get("GITHUB_TOKEN", "").strip()
    repo = env.get("GITHUB_REPOSITORY", "").strip()
    if not token or not repo:
        raise RuntimeError("not_configured")
    reply = requests.post(f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches",
                          json={"ref": "main", "inputs": {"handoff": "true"}}, timeout=(5, 15),
                          headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                                   "X-GitHub-Api-Version": "2022-11-28"})
    if reply.status_code != 204:
        raise DispatchError(reply.status_code)


def _bad(outcome):
    return outcome.get("status") == "error" or bool(outcome.get("failed"))


def loop(*, seconds=LOOP_SECONDS, relay=False, handoff=False, key=LOOP_KEY, env=None, clock=time.time,
         sleep=time.sleep, once=None, send=dispatch, maintenance=maintenance_on, lease=None, state=None):
    """Poll every INTERVAL until ``seconds`` pass, then hand over to a fresh run when ``relay``.

    ``handoff`` marks a run dispatched by the previous loop: if that loop could not release its
    lease, wait for it to lapse instead of exiting, so the chain does not break.
    """
    from app import db
    env = os.environ if env is None else env
    once = once or run
    acquire, renew, release = lease or (db.acquire_lease, db.renew_lease, db.release_lease)
    started = clock()                  # Counted from job start, so a hand-over wait is inside the budget.
    deadline = started + seconds
    init_db()
    owner = acquire(key, LOOP_LEASE)
    while not owner and handoff and clock() - started < HANDOFF_WAIT:
        sleep(60)
        owner = acquire(key, LOOP_LEASE)
    if not owner:
        result = {"status": "loop_running"}
        print(result)
        return result
    passes = partial = streak = worst_streak = 0
    stop, stale_seen = "", set()
    confirmed = clock()

    def still_ours():
        nonlocal confirmed
        try:
            ok = renew(key, owner, LOOP_LEASE)
        except Exception:
            # A DB blip: keep going while the lease cannot have lapsed yet.
            return clock() - confirmed < SAFE_UNCONFIRMED
        if ok:
            confirmed = clock()
        return ok

    try:
        while True:
            try:
                if maintenance():
                    stop = "maintenance"
                    break
                outcome = once()
            except Exception as exc:
                outcome = {"status": "error", "error": type(exc).__name__}
                print(outcome)
            passes += 1
            partial += outcome.get("status") != "finished"
            streak = streak + 1 if _bad(outcome) else 0
            worst_streak = max(worst_streak, streak)
            try:
                stale_seen.update(stale_feeds(clock(), state))
            except Exception:
                stale_seen.add("unknown")
            slot = next_slot(clock())
            if slot >= deadline:
                break
            while clock() < slot:  # Wait in steps so the lease never lapses.
                if not still_ours():
                    stop = "lease_lost"
                    break
                sleep(min(300, max(1, slot - clock())))
            if stop:
                break
            if not still_ours():
                stop = "lease_lost"
                break
        # Health snapshot before letting a new run in: it could change the feed state.
        if stop != "maintenance":
            try:
                stale_seen.update(stale_feeds(clock(), state))
            except Exception:
                stale_seen.add("unknown")
    finally:
        released = False
        for attempt in range(3):
            try:
                release(key, owner)
                released = True
                break
            except Exception:
                if attempt < 2:
                    sleep(5 * 3 ** attempt)
    relayed, relay_error = False, ""
    if relay and stop != "maintenance":
        # Hand over even after a lost lease or bad health: the next run sorts out who owns the loop.
        for attempt in range(3):
            try:
                send(SELF, env)
                relayed = True
                break
            except Exception as exc:
                relay_error = f"http_{exc.status}" if isinstance(exc, DispatchError) else type(exc).__name__
                if attempt < 2:
                    sleep(5 * 4 ** attempt)
    result = {"status": stop or "done", "passes": passes, "partial_passes": partial,
              "worst_bad_streak": worst_streak, "minutes": int((clock() - started) // 60),
              "released": released, "relayed": relayed, "stale": sorted(stale_seen)}
    if relay_error and not relayed:
        result["relay_error"] = relay_error
    print(result)
    if (relay and stop != "maintenance" and not relayed) or stale_seen or worst_streak >= BAD_STREAK:
        result["failed"] = True
    return result


def main(argv):
    if "--loop" in argv:
        try:
            minutes = int(os.getenv("LOOP_MINUTES") or LOOP_SECONDS // 60)
            if minutes < 0:
                raise ValueError("negative minutes")
            minutes = min(minutes, LOOP_SECONDS // 60)
            on_main = os.getenv("GITHUB_REF") == "refs/heads/main"
            outcome = loop(seconds=minutes * 60, relay=on_main, key=LOOP_KEY if on_main else TEST_LOOP_KEY,
                           handoff=on_main and os.getenv("HANDOFF") == "true")
        except Exception as exc:
            print({"status": "error", "error": type(exc).__name__})
            raise SystemExit(1) from None
        if outcome.get("failed"):
            raise SystemExit(1)
        return
    try:
        outcome = run(dry_run="--dry-run" in argv)
    except Exception as exc:
        # Never let a traceback (with bound values) reach the public log.
        print({"status": "error", "error": type(exc).__name__})
        raise SystemExit(1) from None
    if outcome.get("status") == "partial":
        raise SystemExit(1)


if __name__ == "__main__":
    import sys
    main(sys.argv)
