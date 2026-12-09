"""Fill annual EPS, ROE, revenue and cash dividends for the whole market from
MOPS summary reports (one request per report, market and year).

Per-stock MOPSFIN backfills are capped at 48 requests a Taipei day; one summary
request here covers ~1,000 companies. Values are only *filled* into
``financial:official:<symbol>`` rows: an existing official value is never
overwritten, and disagreements are counted for review instead.

Usage: python -m jobs.refresh_mops_bulk [--seconds 600] [--max-requests 60]
"""
import argparse
import copy
import json
import time
from datetime import datetime, timezone

import requests

from app.providers import mops_bulk as mb

STATE_KEY = 'mops_bulk:state'
COOLDOWN_KEY = 'mops_bulk:cooldown'
SNAPSHOT_KEY = 'mops_bulk:snap:{report}:{market}:{year}'
LEASE_KEY = 'mops_bulk'
# Every writer of financial:official:* holds this lease while it read-modify-writes.
WRITE_LEASE_KEY = 'annual:worker'
HISTORY_YEARS = 6          # revenue CAGR needs end-5..end
DIVIDEND_YEARS = 10
PAUSE_SECONDS = 4
WRITE_SECONDS = 140
CURSOR_KEY = 'mops_bulk:write_cursor'
MIN_CODES = 200            # a market page lists ~800-1,100 companies
MARKET_SHARE = 0.9         # share of listed codes that must belong to the market
KEEP_SHARE = 0.8           # a new dividend page must list >=80% of the previous one's codes
FRESH = {'recent': 3 * 86400, 'old': 30 * 86400}
FIELDS = ('eps', 'roe_pct', 'revenue', 'cash_dividend_per_share')
PROVENANCE = {'t163sb04': 'MOPS_bulk_t163sb04', 't51sb02': 'MOPS_bulk_t51sb02',
              't05st09sub': 'MOPS_bulk_t05st09'}
SUFFIX = {'sii': 'TW', 'otc': 'TWO'}
# Snapshots written before the store-time checks (year binding, market and
# size checks) carry no schema and are never replayed or used as a baseline.
SCHEMA = 2


def plan(today_year):
    """All (report, market, year) jobs, most recent years first."""
    end = today_year - 1
    jobs = []
    for year in range(end, end - max(HISTORY_YEARS, DIVIDEND_YEARS), -1):
        for market in ('sii', 'otc'):
            if year > end - HISTORY_YEARS:
                # Ratios first: their caption names the year that binds the income page.
                jobs += [('t51sb02', market, year), ('t163sb04', market, year)]
            jobs.append(('t05st09sub', market, year))
    return jobs


def due(state, job, now, today_year):
    entry = state.get('|'.join(map(str, job)), {})
    if entry.get('status') != 'ok':
        return now >= entry.get('next_attempt', 0)
    # The latest fiscal year keeps changing (annual reports in March, AGM
    # dividends until mid-year); older years only for restatements.
    age = FRESH['recent'] if job[2] >= today_year - 2 else FRESH['old']
    return now - entry.get('at', 0) >= age


def source(report, year, unit, basis, as_of, **extra):
    meta = {'url': mb.BASE + mb.PATHS[report], 'provenance': PROVENANCE[report], 'as_of': as_of,
            'period_start': f'{year}-01-01', 'period_end': f'{year}-12-31', 'unit': unit, 'basis': basis,
            'report': report}
    meta.update(extra)
    return meta


def snapshot_data(report, market, year, html):
    """Parse one page into the compact snapshot that is stored and replayed."""
    if report == 't163sb04':
        return mb.parse_income(html, market, year)
    if report == 't51sb02':
        return mb.parse_ratios(html, market, year)
    parsed = mb.parse_dividends(html, market, year)
    return {'final': mb.fiscal_year_dividends(parsed, year), 'rejected': sorted(parsed['rejected']),
            'codes': parsed['codes']}


def snapshot_codes(report, data):
    return set(data['codes']) if report == 't05st09sub' else set(data)


def accept(report, market, year, data, previous, ratios, allowed):
    """Decide whether a parsed page may replace the stored snapshot.

    Returns None when accepted, 'pending' when it cannot be checked yet, or a
    contract-error reason. A rejected page never replaces the last good one,
    so absence on a wrong, partial or foreign-market page cannot retract data."""
    codes = snapshot_codes(report, data)
    if len(codes) < MIN_CODES:
        return 'too few companies'
    if not isinstance(allowed, _AllCodes):
        suffix = SUFFIX[market]
        inside = sum(1 for c in codes if f'{c}.{suffix}' in allowed)
        if inside < MARKET_SHARE * len(codes):
            return 'companies do not match the market registry'
    if report == 't163sb04':
        if not ratios:
            return 'pending'
        ok, agreeing, compared = mb.year_verified(data, ratios)
        if not ok:
            return f'year not bound ({agreeing}/{compared} EPS agree)'
    if report == 't05st09sub' and previous and isinstance(previous.get('codes'), list):
        if len(codes) < KEEP_SHARE * len(snapshot_codes(report, previous)):
            return 'page shrank against the previous snapshot'
    return None


def observations(report, market, year, data, as_of):
    """Map a stored snapshot to {code: {field: (value, source)}} for one year."""
    out = {}
    if report == 't163sb04':
        for code, row in data.items():
            fields = {}
            if row.get('eps') is not None:
                fields['eps'] = (row['eps'], source(report, year, 'TWD_PER_SHARE',
                                 'reported_full_year_EPS; cumulative_Q4', as_of, market=market))
            if row.get('revenue_thousand') is not None and row['revenue_thousand'] >= 0:
                fields['revenue'] = (row['revenue_thousand'] * 1000, source(report, year, 'TWD',
                                     'reported_Q4_year_to_date', as_of, market=market,
                                     reported_unit='TWD_THOUSAND'))
            if fields:
                out[code] = fields
    elif report == 't51sb02':
        for code, row in data.items():
            if row.get('roe_pct') is not None:
                out[code] = {'roe_pct': (row['roe_pct'], source(report, year, 'PERCENT_POINTS',
                             'reported_annual_financial_analysis_ROE', as_of, market=market))}
    else:
        for code, value in data.get('final', {}).items():
            out[code] = {'cash_dividend_per_share': (value['cash_per_share'], source(
                report, year, 'TWD_PER_SHARE', 'resolved_cash_dividend_for_fiscal_year', as_of,
                market=market, periods=value['periods'], progress=value['progress']))}
    return out


def merge(document, year, fields, retract, counters):
    """Fill absent fields; follow revisions of our own report; never overwrite
    another source. ``retract`` lists our own fields the source no longer supports."""
    rows = document.setdefault('rows', {})
    row = rows.setdefault(str(year), {})
    if row.get('currency') not in (None, 'TWD') or row.get('period_end') not in (None, f'{year}-12-31'):
        counters['incomparable'] += 1   # another currency or fiscal calendar: never touch
        return False
    changed = False
    sources = row.setdefault('field_sources', {})
    for field in retract:
        if sources.get(field, {}).get('provenance', '').startswith('MOPS_bulk_') and field in row:
            del row[field]
            del sources[field]
            counters['retracted'] += 1
            changed = True
    for field, (value, meta) in fields.items():
        old = row.get(field)
        if type(old) in (int, float):
            old_meta = sources.get(field, {})
            if old_meta.get('provenance') == meta['provenance']:
                if abs(old - value) > 1e-9 or old_meta.get('as_of') != meta['as_of']:
                    if abs(old - value) > 1e-9:
                        counters['revised'] += 1
                    row[field] = value
                    sources[field] = meta
                    changed = True
                continue
            if abs(old - value) > max(0.011, abs(old) * 0.001):
                counters['mismatches'].setdefault(field, 0)
                counters['mismatches'][field] += 1
            continue
        if not any(k for k in row if k != 'field_sources'):
            row.update({'currency': 'TWD', 'period_start': f'{year}-01-01', 'period_end': f'{year}-12-31',
                        'source_url': meta['url'], 'provenance': meta['provenance'], 'as_of': meta['as_of']})
        row[field] = value
        sources[field] = meta
        counters['filled'] += 1
        changed = True
    if not sources:
        row.pop('field_sources', None)
    if not row:
        rows.pop(str(year), None)
    return changed


def collect(snapshots):
    """Replay stored snapshots into per-symbol updates and dividend retractions."""
    updates = {}
    retract = {}
    for (report, market, year), snap in snapshots.items():
        as_of = snap.get('as_of', '')
        suffix = SUFFIX[market]
        seen = set()
        for code, fields in observations(report, market, year, snap.get('data', {}), as_of).items():
            updates.setdefault(code + '.' + suffix, {}).setdefault(year, {}).update(fields)
            seen.add(code)
        if report == 't05st09sub':
            # A fresh fiscal-year snapshot without a final full-year value for a
            # company withdraws any value this job wrote earlier for that year.
            retract.setdefault((suffix, year), set()).update(seen)
    return updates, retract


def write(updates, retract, allowed, db, seconds=WRITE_SECONDS, clock=time.monotonic, renew=lambda: True,
          commit=None):
    """Field-level merge into financial:official:*. Returns counters.

    Stops before the 180 s shared lease can lapse; replay makes the rest of
    the work idempotent for the next run."""
    counters = {'documents_written': 0, 'filled': 0, 'revised': 0, 'retracted': 0,
                'incomparable': 0, 'mismatches': {}, 'complete': True}
    deadline = clock() + seconds
    dividend_years = {key for key in retract}
    symbols = allowed_symbols(updates, allowed)
    # Resume where an interrupted write stopped, so late symbols are not starved.
    cursor = (db['get'](CURSOR_KEY, {}) or {}).get('value', 0)
    cursor = cursor if type(cursor) is int and 0 <= cursor < len(symbols) else 0
    symbols = symbols[cursor:] + symbols[:cursor]
    done = 0
    for at in range(0, len(symbols), 80):
        # Re-check ownership before every read-modify-write batch.
        if clock() > deadline or not renew():
            counters['complete'] = False
            break
        chunk = symbols[at:at + 80]
        keys = ['financial:official:' + s for s in chunk]
        current = db['get_many'](keys)
        out = {}
        for symbol, key in zip(chunk, keys):
            if key not in current and symbol not in updates:
                continue
            doc = copy.deepcopy(current.get(key) or {'rows': {}})
            suffix = symbol.rsplit('.', 1)[1]
            code = symbol.split('.')[0]
            years = set(updates.get(symbol, {})) | {y for (m, y) in dividend_years if m == suffix
                                                     and str(y) in doc.get('rows', {})}
            changed = False
            for year in sorted(years):
                fields = updates.get(symbol, {}).get(year, {})
                gone = ['cash_dividend_per_share'] if (
                    (suffix, year) in retract and code not in retract[(suffix, year)]) else []
                if merge(doc, year, fields, gone, counters):
                    changed = True
            if changed:
                doc['updated_at'] = datetime.now(timezone.utc).isoformat()
                doc.setdefault('status', 'partial')
                out[key] = doc
        if out:
            # The commit itself re-verifies the lease; a lapsed lease writes nothing.
            if not (commit or (lambda docs: db['put_many'](docs) or True))(out):
                counters['complete'] = False
                break
            counters['documents_written'] += len(out)
        done += len(chunk)
    total = len(symbols)
    db['put'](CURSOR_KEY, {'value': 0 if counters['complete'] or not total else (cursor + done) % total})
    return counters


def allowed_symbols(updates, allowed):
    """Symbols with new values, plus (in production) every verified symbol so a
    withdrawn dividend can be retracted even when nothing new arrived."""
    names = set(updates)
    if not isinstance(allowed, _AllCodes):
        names |= set(allowed)
    return sorted(s for s in names if s in allowed)


def run(seconds=600, max_requests=60, db=None, fetch=None, now=None, today=None, allowed=None, sleep=time.sleep):
    if db is None:
        from app.db import get, get_many, put, put_many, init_db, leased, owned_lease, renew_lease, put_many_leased
        init_db()
        db = {'get': get, 'get_many': get_many, 'put': put, 'put_many': put_many, 'leased': leased,
              'owned_lease': owned_lease, 'renew_lease': renew_lease, 'put_many_leased': put_many_leased}
    if today is None:
        from app.services.freshness import local_now
        today = local_now().date()
    fetch = fetch or mb.download
    now = time.time() if now is None else now
    started = time.monotonic()
    result = {'requests': 0, 'parsed': {}, 'failures': [], 'contract_errors': 0,
              'state': 'finished', 'stop_reason': None}
    if now < (db['get'](COOLDOWN_KEY, {}) or {}).get('next_attempt', 0):
        return {**result, 'state': 'cooldown', 'stop_reason': 'source_cooldown'}
    if allowed is None:
        from app.services.market_coverage import verified_market_symbols
        allowed = set(verified_market_symbols(db['get'], now=now))
    if not allowed:
        return {**result, 'state': 'blocked_unverified_universe', 'stop_reason': 'no_symbols'}
    with db['leased'](LEASE_KEY, seconds + 180) as ok:
        if not ok:
            return {**result, 'state': 'busy', 'stop_reason': 'worker_busy'}
        # Another runner may have cooled the source between the check and the lease.
        if now < (db['get'](COOLDOWN_KEY, {}) or {}).get('next_attempt', 0):
            return {**result, 'state': 'cooldown', 'stop_reason': 'source_cooldown'}
        state = db['get'](STATE_KEY, {}) or {}
        jobs = plan(today.year)
        for job in jobs:
            if not due(state, job, now, today.year):
                continue
            if result['requests'] >= max_requests:
                result.update(state='limited', stop_reason='request_budget')
                break
            # Leave time for the request itself and the write phase.
            if result['requests']:
                sleep(PAUSE_SECONDS)
            # Reserve one full download and the write phase inside the budget
            # (checked after the pause, right before the request starts).
            if time.monotonic() - started > max(0, seconds - mb.MAX_SECONDS - WRITE_SECONDS):
                result.update(state='limited', stop_reason='time_budget')
                break
            report, market, year = job
            label = '|'.join(map(str, job))
            result['requests'] += 1
            try:
                data = snapshot_data(report, market, year, fetch(report, market, year))
            except mb.SourceBlocked as exc:
                db['put'](COOLDOWN_KEY, {'next_attempt': now + 86400, 'reason': str(exc)[:80], 'job': label})
                result['failures'].append({'job': label, 'error': 'blocked'})
                result.update(state='cooldown', stop_reason='source_cooldown')
                break
            except requests.HTTPError as exc:
                code = getattr(exc.response, 'status_code', None)
                result['failures'].append({'job': label, 'error': f'http_{code}'})
                if code in (401, 403, 429):
                    db['put'](COOLDOWN_KEY, {'next_attempt': now + 86400, 'reason': f'http_{code}', 'job': label})
                    result.update(state='cooldown', stop_reason='source_cooldown')
                    break
                state[label] = {**state.get(label, {}), 'status': 'failed', 'last_attempt': now,
                                'next_attempt': now + 6 * 3600}
                continue
            except (requests.RequestException, mb.ContractError, UnicodeDecodeError) as exc:
                if isinstance(exc, mb.ContractError):
                    result['contract_errors'] += 1
                result['failures'].append({'job': label, 'error': type(exc).__name__, 'detail': str(exc)[:80]})
                # Keep the last good snapshot; only this attempt failed.
                state[label] = {**state.get(label, {}), 'status': 'failed', 'last_attempt': now,
                                'next_attempt': now + 6 * 3600, 'error': type(exc).__name__}
                continue
            key = SNAPSHOT_KEY.format(report=report, market=market, year=year)
            stored_previous = db['get'](key, {}) or {}
            previous = stored_previous.get('data') if stored_previous.get('schema') == SCHEMA else None
            ratio_snap = (db['get'](SNAPSHOT_KEY.format(report='t51sb02', market=market, year=year), {}) or {}
                          if report == 't163sb04' else {})
            ratios = ratio_snap.get('data') if ratio_snap.get('schema') == SCHEMA else None
            problem = accept(report, market, year, data, previous, ratios, allowed)
            if problem == 'pending':
                result['failures'].append({'job': label, 'error': 'pending_year_binding'})
                state[label] = {**state.get(label, {}), 'status': 'pending', 'last_attempt': now,
                                'next_attempt': now + 6 * 3600}
                continue
            if problem:
                result['contract_errors'] += 1
                result['failures'].append({'job': label, 'error': 'rejected_page', 'detail': problem})
                state[label] = {**state.get(label, {}), 'status': 'failed', 'last_attempt': now,
                                'next_attempt': now + 6 * 3600, 'error': 'rejected_page'}
                continue
            db['put'](key, {'schema': SCHEMA, 'at': now, 'as_of': str(today), 'data': data})
            count = len(data['final']) if report == 't05st09sub' else len(data)
            result['parsed'][label] = count
            state[label] = {'status': 'ok', 'at': now, 'count': count}
        db['put'](STATE_KEY, state)
        keys = [SNAPSHOT_KEY.format(report=r, market=m, year=y) for r, m, y in jobs]
        stored = {}
        for at in range(0, len(keys), 40):
            stored.update(db['get_many'](keys[at:at + 40]))
        snapshots = {job: stored[key] for job, key in zip(jobs, keys)
                     if isinstance(stored.get(key), dict) and stored[key].get('schema') == SCHEMA}
        result['snapshots'] = len(snapshots)
        updates, retract = collect(snapshots)
        result['outside_universe'] = sum(1 for s in updates if s not in allowed)
        with db['owned_lease'](WRITE_LEASE_KEY, 180) as owner:
            if not owner:
                result['written'] = 'deferred_busy'
                if result['state'] == 'finished':
                    result.update(state='limited', stop_reason='write_lease_busy')
            else:
                result['written'] = write(updates, retract, allowed, db,
                                          renew=lambda: db['renew_lease'](WRITE_LEASE_KEY, owner, 180),
                                          commit=lambda docs: db['put_many_leased'](docs, WRITE_LEASE_KEY, owner))
                if not result['written']['complete'] and result['state'] == 'finished':
                    result.update(state='limited', stop_reason='write_budget')
    if result['failures'] and result['state'] == 'finished':
        result['state'] = 'partial'
    return result


class MemoryDB(dict):
    """In-process store for --dry-run: fetches and parses, writes nothing."""

    def as_db(self):
        from contextlib import contextmanager

        @contextmanager
        def leased(key, seconds):
            yield True

        @contextmanager
        def owned_lease(key, seconds):
            yield 'dry-run'
        return {'get': lambda k, d=None: self.get(k, d), 'get_many': lambda keys: {k: self[k] for k in keys if k in self},
                'put': self.__setitem__, 'put_many': self.update, 'leased': leased,
                'owned_lease': owned_lease, 'renew_lease': lambda key, owner, seconds: True,
                'put_many_leased': lambda docs, key, owner: self.update(docs) or True}


def dry_run_summary(store, years):
    counts = {}
    for key, doc in store.items():
        if not key.startswith('financial:official:'):
            continue
        for year, row in doc.get('rows', {}).items():
            for field in FIELDS:
                if type(row.get(field)) in (int, float):
                    counts.setdefault(field, {}).setdefault(year, 0)
                    counts[field][year] += 1
    samples = {s: store.get('financial:official:' + s, {}).get('rows', {}) for s in ('2330.TW', '6488.TWO', '2884.TW')}
    samples = {s: {y: {f: r.get(f) for f in FIELDS if f in r} for y, r in rows.items()} for s, rows in samples.items()}
    return {'symbols': sum(k.startswith('financial:official:') for k in store), 'field_year_counts': counts,
            'samples': samples}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--seconds', type=int, default=600)
    parser.add_argument('--max-requests', type=int, default=60)
    parser.add_argument('--dry-run', action='store_true', help='fetch and parse only; never touch the database')
    args = parser.parse_args()
    if args.dry_run:
        from datetime import date
        store = MemoryDB()
        result = run(seconds=args.seconds, max_requests=args.max_requests, db=store.as_db(),
                     today=date.today(), allowed=_AllCodes())
        result['dry_run'] = dry_run_summary(store, HISTORY_YEARS)
    else:
        result = run(seconds=args.seconds, max_requests=args.max_requests)
    print(json.dumps(result, ensure_ascii=False, default=str), flush=True)
    # A changed page layout is real breakage: show it red. Cooldowns, budgets
    # and transient network errors are expected and retried by the schedule.
    if result.get('contract_errors'):
        raise SystemExit(1)


class _AllCodes(frozenset):
    """Dry-run universe: every four-digit TW/TWO symbol."""

    def __contains__(self, symbol):
        import re
        return isinstance(symbol, str) and re.fullmatch(r'\d{4}\.(TW|TWO)', symbol) is not None

    def __bool__(self):
        return True

    def __iter__(self):
        return iter(())


if __name__ == '__main__':
    main()
