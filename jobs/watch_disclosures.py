"""Fetch official material news and insider transfer filings; push watchlist matches to LINE.

Runs all day, including after the close and on weekends, because notices are
filed outside trading hours. The first COMPLETE answer of each feed only
records a baseline, so turning this on never floods anyone with old notices.
Logs counts and exception class names only, never subscriber ids or message text
(the repository and its Actions logs are public).

GitHub's cron fires this workflow only a few times a day, so ``--loop`` keeps
one run polling every 15 minutes for about 5 h 10 min and then dispatches the
workflow again (self-relay). The workflow's concurrency group keeps a single
loop; late scheduled runs wait as the next run and restart the chain if it
broke. Between passes, and on passes where no feed changed, the database is
left alone so Neon can suspend it (2026-12-19: the always-awake loop helped
use up the free compute quota).
"""
import hashlib
import json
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


INTERVAL = 15 * 60
OFFSET = 7 * 60                    # Passes at :07, :22, :37, :52.
LOOP_SECONDS = 5 * 3600 + 10 * 60  # The step allows 350 min: 40 min left for the last pass and hand-over.
REFRESH = 2 * 3600                 # Write to the database at least this often (STALE is 3 h).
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
                          json={"ref": "main"}, timeout=(5, 15),
                          headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                                   "X-GitHub-Api-Version": "2022-11-28"})
    if reply.status_code != 204:
        raise DispatchError(reply.status_code)


def _fingerprint(payload):
    """Content hash that ignores row order (a reordered answer is not news)."""
    def digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
    rows = payload.get("records") if isinstance(payload, dict) else payload
    if isinstance(rows, list):
        # A cut-off answer turning complete matters (the first complete one sets the baseline).
        complete = payload.get("complete") if isinstance(payload, dict) else True
        return digest([complete, sorted(digest(row) for row in rows)])
    return digest(payload)


def quiet_passes(*, fetch=None, full=None, maintenance=None, clock=time.time, refresh=REFRESH):
    """A pass function that leaves the database alone while nothing changed.

    Neon suspends the database after 5 idle minutes and bills the time it is awake, so the
    feeds are fetched first (no database) and compared with what the last database pass saw.
    The database is used only when a feed's content changed, a feed that failed then answers
    again, the last database pass did not finish cleanly, or ``refresh`` has passed.
    """
    fetch = fetch or disclosures._load
    full = full or run
    maintenance = maintenance or maintenance_on
    memo = {"prints": {}, "errors": set(), "at": None, "clean": False, "started": None, "ok_at": {}, "before": {}}
    names = {url: f"{kind}:{market}" for (kind, market), url in disclosures.FEEDS.items()}

    def one():
        now = clock()
        memo["started"] = now if memo["started"] is None else memo["started"]
        payloads, prints, errors = {}, {}, set()
        for (kind, market), url in disclosures.FEEDS.items():
            try:
                payloads[url] = fetch(url)
                prints[url] = _fingerprint(payloads[url])
                disclosures.fetch(kind, market, lambda _url, _p=payloads[url]: _p)  # parses = usable answer
                memo["ok_at"][url] = now
            except Exception as exc:
                payloads[url] = payloads.get(url, exc)  # an unparsable answer is left for run() to record
                errors.add(url)
                # Tracked here too: a long outage that ends before the run does must still count.
                # Before the first success of this run, count from the last success the database saw.
                since = memo["ok_at"].get(url, memo["before"].get(url, memo["started"]))
                if now - since > STALE:
                    one.stale_seen.add(names[url])
        changed = any(memo["prints"].get(url) != fp for url, fp in prints.items())
        recovered = bool(memo["errors"] - errors)
        due = memo["at"] is None or now - memo["at"] >= refresh
        if not (changed or recovered or due or not memo["clean"]):
            memo["errors"] |= errors  # so a feed that fails now and answers later is recorded then
            return {"status": "finished", "database": "skipped", "feed_errors": len(errors)}
        if maintenance():
            return {"status": "maintenance"}

        def loader(url):
            value = payloads[url]
            if isinstance(value, Exception):
                raise value
            return value
        memo["clean"] = False  # if the pass crashes, the next one writes again
        if memo["at"] is None:  # first database pass: an outage may have started in an earlier run
            for (kind, market), url in disclosures.FEEDS.items():
                last = disclosures.feed_state(kind, market).get("last_success_at")
                if isinstance(last, (int, float)):
                    memo["before"][url] = last
                    if url in errors and url not in memo["ok_at"] and now - last > STALE:
                        one.stale_seen.add(names[url])  # already out for 3 h when this run began
        outcome = full(loader=loader)
        # A LINE quota stop waits for the refresh instead of waking the database every 15 min.
        memo.update(prints={**memo["prints"], **prints}, errors=errors, at=clock(),
                    clean=outcome.get("status") in ("finished", "partial") and not outcome.get("failed"))
        return outcome
    one.stale_seen = set()
    return one


def _bad(outcome):
    return outcome.get("status") == "error" or bool(outcome.get("failed"))


def loop(*, seconds=LOOP_SECONDS, relay=False, env=None, clock=time.time, sleep=time.sleep, once=None,
         send=dispatch, state=None):
    """Poll every INTERVAL until ``seconds`` pass, then hand over to a fresh run when ``relay``.

    One loop at a time is GitHub's job (workflow concurrency group), not a database lease, so
    waiting between passes never touches the database.
    """
    env = os.environ if env is None else env
    once = once or quiet_passes(clock=clock)
    started = clock()
    deadline = started + seconds
    passes = partial = streak = worst_streak = skipped = 0
    stop = ""
    while True:
        try:
            outcome = once()
        except Exception as exc:
            outcome = {"status": "error", "error": type(exc).__name__}
            print(outcome)
        if outcome.get("status") == "maintenance":
            stop = "maintenance"
            break
        passes += 1
        skipped += outcome.get("database") == "skipped"
        partial += outcome.get("status") != "finished"
        streak = streak + 1 if _bad(outcome) else 0
        worst_streak = max(worst_streak, streak)
        slot = next_slot(clock())
        if slot >= deadline:
            break
        while clock() < slot:
            sleep(min(300, max(1, slot - clock())))
    stale = []
    if stop != "maintenance":
        try:
            stale = stale_feeds(clock(), state)
        except Exception:
            stale = ["unknown"]
        stale = sorted(set(stale) | getattr(once, "stale_seen", set()))
    relayed, relay_error = False, ""
    if relay and stop != "maintenance":
        for attempt in range(3):
            try:
                send(SELF, env)
                relayed = True
                break
            except Exception as exc:
                relay_error = f"http_{exc.status}" if isinstance(exc, DispatchError) else type(exc).__name__
                if attempt < 2:
                    sleep(5 * 4 ** attempt)
    result = {"status": stop or "done", "passes": passes, "database_skipped": skipped, "partial_passes": partial,
              "worst_bad_streak": worst_streak, "minutes": int((clock() - started) // 60),
              "relayed": relayed, "stale": stale}
    if relay_error and not relayed:
        result["relay_error"] = relay_error
    print(result)
    if (relay and stop != "maintenance" and not relayed) or stale or worst_streak >= BAD_STREAK:
        result["failed"] = True
    return result


def main(argv):
    if "--loop" in argv:
        try:
            minutes = int(os.getenv("LOOP_MINUTES") or LOOP_SECONDS // 60)
            if minutes < 0:
                raise ValueError("negative minutes")
            minutes = min(minutes, LOOP_SECONDS // 60)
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
