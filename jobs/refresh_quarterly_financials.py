"""Download MOPS quarterly income summaries (t163sb04, one request per market-quarter).

Keeps the last 13 fiscal quarters so single quarters, year-over-year changes
and trailing four quarters can be derived. Quarters older than the latest two
are downloaded once; the latest two are refreshed when older than 3 days,
because late filers and restatements arrive after the deadline.

Usage: python -m jobs.refresh_quarterly_financials [--max-requests 8] [--seconds 600]
"""
import argparse
import time
from datetime import date

from app.db import get, init_db, leased, put
from app.providers import mops_bulk as mb
from app.providers import quarterly_financials as qf
from app.services.freshness import local_now

MARKETS = {'TW': 'sii', 'TWO': 'otc'}
KEEP_QUARTERS = 13
REFRESH_SECONDS = 3 * 86400
PAUSE_SECONDS = 4
QUARTER_END = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}


def quarters(today, count=KEEP_QUARTERS):
    """Newest first: (year, season) whose quarter has ended."""
    year, q = today.year, (today.month - 1) // 3  # the quarter before the current one
    if q == 0:
        year, q = year - 1, 4
    out = []
    while len(out) < count:
        out.append((year, q))
        year, q = (year, q - 1) if q > 1 else (year - 1, 4)
    return out


def _same(a, b):
    return a.get('eps') == b.get('eps') and a.get('revenue') == b.get('revenue')


def verify(market, year, q, rows, read=get):
    """The page shows no fiscal year, so bind it with two checks before storing.

    1. Not the same table as a stored snapshot of the same quarter in another
       year (catches a server that ignored the requested year).
    2. Cumulative revenue of the general-industry companies does not shrink
       from the previous quarter of the same year (when that is stored).
    Returns (problem or None, verified flag).
    """
    verified = False
    for other in [y for y in range(year - 4, year + 5) if y != year]:
        doc = read(qf.snapshot_key(market, other, f'{q:02d}')) or {}
        old = doc.get('rows') or {}
        common = [c for c in rows if c in old]
        # A quarantined snapshot still counts as conflict evidence, never as proof.
        if len(common) >= 50 and sum(_same(rows[c], old[c]) for c in common) >= 0.9 * len(common):
            return 'same_as_other_year', False
        verified = verified or (len(common) >= 50 and not doc.get('quarantined'))
    if q > 1:
        prev_doc = read(qf.snapshot_key(market, year, f'{q - 1:02d}')) or {}
        prev = {} if prev_doc.get('quarantined') else (prev_doc.get('rows') or {})
        pairs = [(rows[c].get('revenue'), prev[c].get('revenue')) for c in rows
                 if c in prev and rows[c].get('sector') == 'general' and prev[c].get('sector') == 'general'
                 and rows[c].get('revenue') is not None and prev[c].get('revenue') is not None]
        if len(pairs) >= 50:
            if sum(now >= before for now, before in pairs) < 0.9 * len(pairs):
                return 'cumulative_shrank', False
            verified = True
    return None, verified


def reverify(market, keep, read=get, write=put):
    """Re-check every stored quarter of a market once a neighbour arrives.

    Downloads go newest first, so a quarter's same-year predecessor or its other
    years usually arrive later; this runs locally with no extra requests.
    A quarter that now fails is quarantined and ignored by the summary.
    """
    changed = 0
    for year, q in keep:
        key = qf.snapshot_key(market, year, f'{q:02d}')
        doc = read(key)
        if not doc or not doc.get('rows'):
            continue
        problem, verified = verify(market, year, q, doc['rows'], read)
        quarantined = problem is not None
        if doc.get('year_verified') != verified or doc.get('quarantined', False) != quarantined:
            write(key, {**doc, 'year_verified': verified, 'quarantined': quarantined, 'problem': problem})
            changed += 1
    return changed


def run(*, max_requests=8, seconds=600, now=None, download=None, pause=PAUSE_SECONDS):
    init_db()
    now = now or local_now()
    started = time.monotonic()
    download = download or (lambda market, year, season: mb.download('t163sb04', market, year, season=season))
    with leased('quarterly_financials:worker', seconds + 120) as owned:
        if not owned:
            return {'status': 'busy'}
        done = skipped = failed = 0
        wanted = quarters(now.date())
        for index, (year, q) in enumerate(wanted):
            for market, typek in MARKETS.items():
                key = qf.snapshot_key(market, year, f'{q:02d}')
                record = get(key)
                recent = index < 2
                if record and (not recent or time.time() - record.get('at', 0) < REFRESH_SECONDS):
                    continue
                if done + failed + skipped >= max_requests or time.monotonic() - started > seconds:
                    return _finish(done, skipped, failed, 'budget')
                try:
                    html = download(typek, year, f'{q:02d}')
                except Exception:
                    # Redirects, throttling and timeouts: stop politely and retry next run.
                    failed += 1
                    return _finish(done, skipped, failed, 'download_failed')
                try:
                    rows = qf.parse(html, typek, year, f'{q:02d}')
                except mb.ContractError:
                    if unpublished(html):
                        skipped += 1  # not filed yet; keep any older snapshot
                    else:
                        failed += 1  # the page changed shape: surface it, do not hide it as a skip
                    time.sleep(pause)
                    continue
                problem, verified = verify(market, year, q, rows)
                # Store even a conflicting download, quarantined, so reverify() also
                # quarantines the stored snapshot it collides with (which may be the bad one).
                put(key, {'at': time.time(), 'year': year, 'quarter': q, 'market': market,
                          'basis': 'ytd_cumulative_thousand_twd', 'year_verified': verified,
                          'quarantined': problem is not None, 'problem': problem, 'rows': rows})
                reverify(market, wanted)
                if problem:
                    failed += 1
                else:
                    done += 1
                time.sleep(pause)
        return _finish(done, skipped, failed, 'complete')


def unpublished(html):
    """MOPS answers an unfiled quarter with a no-data notice and no company table."""
    return ('查無' in html or '無符合' in html or '尚未' in html) and '公司代號' not in html


def _finish(done, skipped, failed, reason):
    result = {'status': 'partial' if failed else 'finished', 'downloaded': done, 'skipped': skipped,
              'failed': failed, 'stopped': reason}
    print(result)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--max-requests', type=int, default=8)
    parser.add_argument('--seconds', type=int, default=600)
    args = parser.parse_args()
    outcome = run(max_requests=args.max_requests, seconds=args.seconds)
    if outcome['status'] == 'partial':
        raise SystemExit(1)
