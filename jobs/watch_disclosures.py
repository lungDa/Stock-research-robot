"""Fetch official material news and insider transfer filings; push watchlist matches to LINE.

Runs all day, including after the close and on weekends, because notices are
filed outside trading hours. The first COMPLETE answer of each feed only
records a baseline, so turning this on never floods anyone with old notices.
Logs counts and exception class names only, never subscriber ids or message text
(the repository and its Actions logs are public).
"""
import time

from app.db import init_db, leased
from app.services import disclosures
from app.services.accounts import can_use_personal
from app.services.watchlist import subscribed, watches

QUOTA_RESERVE = 25
# The official feeds list the current day's filings, and GitHub may run this schedule only a
# few times a day. A failed fetch turns the job red when the feed's last success is older than
# this, because notices may then have been missed; a shorter gap is only a warning annotation.
STALE_AFTER_HOURS = 3


def recipients():
    return {u: set(watches(u)) for u in subscribed() if can_use_personal(u)}


def run(*, dry_run=False, loader=None, push=None, quota=None):
    init_db()
    with leased("disclosures:worker", 600) as owned:
        if not owned:
            return {"status": "busy"}
        audience = {} if dry_run else recipients()
        feeds, errors, fresh, stale = {}, 0, 0, []
        for (kind, market) in disclosures.FEEDS:
            state = disclosures.feed_state(kind, market)
            try:
                events, complete = disclosures.fetch(kind, market, loader)
            except Exception as exc:
                errors += 1
                if not dry_run:
                    disclosures.save_state(kind, market, last_error_at=time.time(), last_error=type(exc).__name__)
                age = time.time() - float(state.get("last_success_at") or 0)
                feeds[f"{kind}:{market}"] = {"status": "error", "error": type(exc).__name__,
                                             "hours_since_success": round(age / 3600, 1) if age < 1e8 else None}
                if age > STALE_AFTER_HOURS * 3600:
                    stale.append(f"{kind}:{market}")
                else:
                    print(f"::warning::{kind}:{market} fetch failed ({type(exc).__name__}); last success under "
                          f"{STALE_AFTER_HOURS} h ago")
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
                  "feeds": feeds, "stale": stale, "new_or_revised": fresh, **delivery}
        print(result)
        return result


def main(argv):
    try:
        outcome = run(dry_run="--dry-run" in argv)
    except Exception as exc:
        # Never let a traceback (with bound values) reach the public log.
        print({"status": "error", "error": type(exc).__name__})
        raise SystemExit(1) from None
    # A slow feed that succeeded recently is only a warning; a feed whose last success is old
    # enough that notices may be missing, or a LINE push that failed, fails the run.
    if outcome.get("stale") or outcome.get("failed"):
        raise SystemExit(1)


if __name__ == "__main__":
    import sys
    main(sys.argv)
