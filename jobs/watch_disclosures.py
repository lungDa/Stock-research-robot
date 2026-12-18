"""Fetch official material news and insider transfer filings; push watchlist matches to LINE.

Runs all day, including after the close and on weekends, because notices are
filed outside trading hours. The first COMPLETE answer of each feed only
records a baseline, so turning this on never floods anyone with old notices.
Logs counts and exception class names only, never subscriber ids or message text
(the repository and its Actions logs are public).

GitHub's cron fires this workflow only a few times a day, so ``--loop`` keeps
one run polling every 15 minutes for about 5 h 40 min and then dispatches the
workflow again (self-relay). A DB lease keeps a single loop alive; late
scheduled runs see it and exit at once, and they restart the chain if it broke.
"""
import os
import time

from app.db import init_db, leased
from app.services import disclosures
from app.services.accounts import can_use_personal
from app.services.watchlist import subscribed, watches

QUOTA_RESERVE = 25


def recipients():
    return {u: set(watches(u)) for u in subscribed() if can_use_personal(u)}


def run(*, dry_run=False, loader=None, push=None, quota=None):
    init_db()
    with leased("disclosures:worker", 600) as owned:
        if not owned:
            return {"status": "busy"}
        audience = {} if dry_run else recipients()
        feeds, errors, fresh = {}, 0, 0
        for (kind, market) in disclosures.FEEDS:
            state = disclosures.feed_state(kind, market)
            try:
                events, complete = disclosures.fetch(kind, market, loader)
            except Exception as exc:
                errors += 1
                if not dry_run:
                    disclosures.save_state(kind, market, last_error_at=time.time(), last_error=type(exc).__name__)
                feeds[f"{kind}:{market}"] = {"status": "error", "error": type(exc).__name__}
                continue
            if dry_run:  # preview: read only, nothing stored or queued
                feeds[f"{kind}:{market}"] = {"status": "preview", "events": len(events), "complete": complete}
                continue
            baseline = not state.get("baselined")
            if baseline and not complete:
                # A partial first answer would make the rest look new next time.
                feeds[f"{kind}:{market}"] = {"status": "waiting_complete_baseline", "events": len(events)}
                continue
            new_ids = disclosures.ingest(events, audience, baseline=baseline)
            fresh += len(new_ids)
            disclosures.save_state(kind, market, baselined=True, last_success_at=time.time(),
                                   last_count=len(events), complete=complete)
            feeds[f"{kind}:{market}"] = {"status": "baseline" if baseline else "ok", "events": len(events),
                                         "new": len(new_ids), "complete": complete}
        delivery = {"sent": 0, "failed": 0}
        if not dry_run:
            if push is None:
                from app.channels.line import push_payload as line_push, quota as line_quota
                push, quota = line_push, (quota or line_quota)
            # Keep LINE quota for the scheduled ranking and watchlist reports.
            delivery = disclosures.send_pending(
                push, (quota() if quota else 1000) - QUOTA_RESERVE,
                allowed=lambda user, symbol: symbol in audience.get(user, ()))
        result = {"status": "partial" if errors or delivery.get("failed") else "finished",
                  "feeds": feeds, "new_or_revised": fresh, **delivery}
        print(result)
        return result


LOOP_KEY = "disclosures:loop"
LOOP_LEASE = 30 * 60               # Renewed at every pass and while waiting.
INTERVAL = 15 * 60
OFFSET = 7 * 60                    # Passes at :07, :22, :37, :52.
LOOP_SECONDS = 5 * 3600 + 40 * 60  # The job allows 6 h; leave room for setup and the last pass.
STALE = 3 * 3600                   # A feed without success this long fails the run.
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


def dispatch(workflow, env):  # pragma: no cover - calls GitHub
    import requests
    token = env.get("GITHUB_TOKEN", "").strip()
    repo = env.get("GITHUB_REPOSITORY", "").strip()
    if not token or not repo:
        raise RuntimeError("not_configured")
    reply = requests.post(f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches",
                          json={"ref": "main"}, timeout=(5, 15),
                          headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                                   "X-GitHub-Api-Version": "2022-11-28"})
    if reply.status_code != 204:
        raise RuntimeError(f"http_{reply.status_code}")


def loop(*, seconds=LOOP_SECONDS, relay=False, env=None, clock=time.time, sleep=time.sleep,
         once=None, send=dispatch, maintenance=maintenance_on, lease=None, state=None):
    """Poll every INTERVAL until ``seconds`` pass, then hand over to a fresh run when ``relay``."""
    from app import db
    env = os.environ if env is None else env
    once = once or run
    acquire, renew, release = lease or (db.acquire_lease, db.renew_lease, db.release_lease)
    init_db()
    owner = acquire(LOOP_KEY, LOOP_LEASE)
    if not owner:
        result = {"status": "loop_running"}
        print(result)
        return result
    started = clock()
    deadline = started + seconds
    passes, partial, stop = 0, 0, ""

    def still_ours():
        try:
            return renew(LOOP_KEY, owner, LOOP_LEASE)
        except Exception:
            return True  # A DB blip: keep going; a lapsed lease shows up as False once it is back.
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
    finally:
        try:
            release(LOOP_KEY, owner)
        except Exception:
            pass  # It expires on its own within LOOP_LEASE.
    relayed = False
    if relay and not stop:
        for attempt in range(3):
            try:
                send(SELF, env)
                relayed = True
                break
            except Exception:
                if attempt < 2:
                    sleep(5 * 4 ** attempt)
    try:
        stale = [] if stop == "maintenance" else stale_feeds(clock(), state)
    except Exception:
        stale = ["unknown"]
    result = {"status": stop or "done", "passes": passes, "partial_passes": partial,
              "minutes": int((clock() - started) // 60), "relayed": relayed, "stale": stale}
    print(result)
    if (relay and not stop and not relayed) or stale:
        result["failed"] = True
    return result


def main(argv):
    if "--loop" in argv:
        try:
            minutes = int(os.getenv("LOOP_MINUTES") or LOOP_SECONDS // 60)
            minutes = max(0, min(minutes, LOOP_SECONDS // 60))
            outcome = loop(seconds=minutes * 60, relay=os.getenv("GITHUB_REF") == "refs/heads/main")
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
