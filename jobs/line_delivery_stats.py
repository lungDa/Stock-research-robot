"""How punctual the scheduled LINE reports are (priority list item 6).

Reads the delivery outboxes (kept 7 days by jobs/maintenance) and, for each trading day and
report, takes the time LINE accepted the last message of that report across every recipient
(``accepted_at``, written by jobs.recommend.deliver since 2026-12-31). On time = within
``GRACE`` of the scheduled minute. A day's result is kept in one history document (90 days),
so the rate keeps accumulating after the outboxes are gone.

States per report and day: on_time (from 1 min before to 2 min after; the digest from 18:17
to 19:02), early, late, partial (some message not sent), missed (trading day,
no outbox, and the slot's run did not finish as closed/no_subscribers), not_due (it did),
no_outbox (digest only: an empty watchlist also sends nothing, so it is not called missed),
unknown (sent before accepted_at existed, or a LINE 409 re-acceptance of an earlier send). Prints one ``LINE_DELIVERY`` JSON line
with dates, states, minutes and counts only (no recipients, no message text).

The 19:00 digest waits up to 20:00 for the day's closes on purpose (jobs/watch_digest.WAIT_UNTIL),
so a late digest is often that wait, not a fault; it is reported, not hidden.

Usage: python -m jobs.line_delivery_stats
"""
import json
from datetime import datetime, timedelta

from app.db import documents_with_prefix, get, put
from app.services.freshness import local_now
from app.services.trading_calendar import session

HISTORY = 'jobs:line_delivery:history'
KEEP_DAYS = 90
LOOKBACK_DAYS = 7          # The outboxes' retention (jobs/maintenance.py).
GRACE = 120                # Seconds after the scheduled minute.
EARLY = 60                 # Ranking pushes: more than this many seconds before the minute is 'early'.
READY = (20, 5)            # Today counts from here (the digest may wait until 20:00; runs at 20:10).
REPORTS = (                # (name, outbox prefix, slot or None, scheduled hour, minute)
    ('top10_morning', 'recommendations', 'morning', 11, 30),
    ('four_morning', 'four_rankings', 'morning', 11, 30),
    ('digest', 'watch_digest', None, 19, 0),
    ('top10_evening', 'recommendations', 'evening', 19, 30),
    ('four_evening', 'four_rankings', 'evening', 19, 30),
)
# The digest is meant to go out as soon as the day's closes are in, from 18:17 (README,
# jobs/watch_digest), with 19:00 as the deadline: before 18:17 would be early.
OPENS = {'digest': (18, 17)}


def judge(docs, scheduled, finished=None, opens=None):
    """One report on one day from its outboxes (one per recipient)."""
    if not docs:
        if finished is None:
            return {'state': 'no_outbox'}
        return {'state': 'not_due' if finished in ('closed', 'no_subscribers') else 'missed'}
    entries = [entry for doc in docs for entry in (doc.get('messages') or []) if isinstance(entry, dict)]
    if not entries or not all(entry.get('sent') for entry in entries):
        return {'state': 'partial', 'recipients': len(docs)}
    times = [entry.get('accepted_at') for entry in entries]
    if not all(isinstance(t, (int, float)) for t in times):
        return {'state': 'unknown', 'recipients': len(docs)}
    delay = max(times) - scheduled.timestamp()
    earliest = (opens or scheduled).timestamp() - (0 if opens else EARLY)
    state = 'early' if max(times) < earliest else 'on_time' if delay <= GRACE else 'late'
    return {'state': state, 'delay_min': round(delay / 60, 1),
            'recipients': len(docs)}


def day_result(day, read_prefix, tz, read=get):
    from app.services.ranking_diagnostics import github_completed_key
    out = {}
    for name, prefix, slot, hour, minute in REPORTS:
        key = f'{prefix}:outbox:{day}:' + (f'{slot}:' if slot else '')
        docs = list(read_prefix(key).values())
        scheduled = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
        finished = None
        if slot and not docs:
            finished = (read(github_completed_key(slot, str(day)), {}) or {}).get('outcome', '')
        opening = OPENS.get(name)
        opens = datetime(day.year, day.month, day.day, *opening, tzinfo=tz) if opening else None
        out[name] = judge(docs, scheduled, finished, opens)
    return out


def summarize(history):
    counts = {}
    for day in history.values():
        for name, row in day.items():
            bucket = counts.setdefault(name, {})
            bucket[row['state']] = bucket.get(row['state'], 0) + 1
    rate = {}
    for name, bucket in counts.items():
        known = bucket.get('on_time', 0) + bucket.get('late', 0) + bucket.get('early', 0)
        due = known + bucket.get('missed', 0) + bucket.get('partial', 0)
        rate[name] = {'on_time_of_sent': round(bucket.get('on_time', 0) / known, 3) if known else None,
                      'on_time_of_due': round(bucket.get('on_time', 0) / due, 3) if due else None,
                      'samples': known}
    return counts, rate


def run(now=None, read_prefix=None, read=get, write=put):
    now = now or local_now()
    read_prefix = read_prefix or (lambda key: documents_with_prefix(key, limit=200))
    calendar = {}
    def cached(key, default=None):
        if key not in calendar:
            calendar[key] = read(key, default)
        return calendar[key]
    stored = read(HISTORY, {}) or {}
    days = dict(stored.get('days') or {})
    checked = []
    for back in range(LOOKBACK_DAYS):
        day = now.date() - timedelta(days=back)
        if back == 0 and (now.hour, now.minute) < READY:
            continue   # Today is judged once every report had time to go out (re-judged later).
        if session(day, cached) is not True:
            continue   # Closed, or the calendar is unknown: nothing was due.
        days[str(day)] = day_result(day, read_prefix, now.tzinfo, read)
        checked.append(str(day))
    cutoff = str(now.date() - timedelta(days=KEEP_DAYS))
    days = {d: row for d, row in days.items() if d >= cutoff}
    counts, rate = summarize(days)
    write(HISTORY, {'days': days, 'checked_at': now.isoformat()})
    return {'state': 'ok', 'checked_days': checked, 'days': len(days), 'counts': counts, 'rate': rate,
            'latest': {d: {n: {k: v for k, v in r.items() if k in ('state', 'delay_min')} for n, r in days[d].items()}
                       for d in checked[:2]}}


def main():  # pragma: no cover - entry point
    try:
        result = run()   # No init_db(): it imports the whole app (pandas); the tables exist.
    except Exception as exc:   # The type only.
        result = {'state': 'failed', 'error': type(exc).__name__}
    print('LINE_DELIVERY ' + json.dumps(result, sort_keys=True), flush=True)


if __name__ == '__main__':
    main()
