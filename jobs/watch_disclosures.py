"""Fetch official material news and insider transfer filings; push watchlist matches to LINE.

Runs all day, including after the close and on weekends, because notices are
filed outside trading hours. The first successful run of each feed only records
a baseline, so turning this on never floods anyone with the day's old notices.
Logs counts only, never subscriber ids or message text.
"""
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
        feeds, fresh, errors = {}, [], 0
        for (kind, market) in disclosures.FEEDS:
            state = disclosures.feed_state(kind, market)
            try:
                events, complete = disclosures.fetch(kind, market, loader)
            except Exception as exc:
                errors += 1
                disclosures.save_state(kind, market, last_error_at=time.time(), last_error=type(exc).__name__)
                feeds[f"{kind}:{market}"] = {"status": "error", "error": type(exc).__name__}
                continue
            baseline = not state.get("baselined")
            new_ids = disclosures.ingest(events, baseline=baseline)
            fresh += new_ids
            disclosures.save_state(kind, market, baselined=True, last_success_at=time.time(),
                                   last_count=len(events), complete=complete)
            feeds[f"{kind}:{market}"] = {"status": "baseline" if baseline else "ok", "events": len(events),
                                         "new": len(new_ids), "complete": complete}
        queued = disclosures.queue(fresh, recipients()) if fresh else 0
        delivery = {"sent": 0, "failed": 0}
        if not dry_run:
            if push is None:
                from app.channels.line import push as line_push, quota as line_quota
                push, quota = line_push, (quota or line_quota)
            # Keep LINE quota for the scheduled ranking and watchlist reports.
            delivery = disclosures.send_pending(push, (quota() if quota else 1000) - QUOTA_RESERVE)
        result = {"status": "partial" if errors or delivery.get("failed") else "finished",
                  "feeds": feeds, "queued": queued, **delivery}
        print(result)
        return result


if __name__ == "__main__":
    import sys
    outcome = run(dry_run="--dry-run" in sys.argv)
    if outcome.get("status") == "partial":
        raise SystemExit(1)
