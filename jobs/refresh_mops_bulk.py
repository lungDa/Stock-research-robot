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
DIVIDEND_KEY = 'mops_bulk:dividends:{market}:{year}'
LEASE_KEY = 'mops_bulk'
HISTORY_YEARS = 6          # revenue CAGR needs end-5..end
DIVIDEND_YEARS = 10
PAUSE_SECONDS = 4
FRESH = {'recent': 7 * 86400, 'old': 30 * 86400}
FIELDS = ('eps', 'roe_pct', 'revenue', 'cash_dividend_per_share')
PROVENANCE = {'t163sb04': 'MOPS_bulk_t163sb04', 't51sb02': 'MOPS_bulk_t51sb02',
              't05st09sub': 'MOPS_bulk_t05st09'}


def plan(today_year):
    """All (report, market, year) jobs, most recent years first."""
    end = today_year - 1
    jobs = []
    for year in range(end, end - HISTORY_YEARS, -1):
        for market in ('sii', 'otc'):
            jobs += [('t163sb04', market, year), ('t51sb02', market, year)]
    # Fiscal year Y needs decisions announced in Y (interim) and Y+1 (annual/Q4).
    for year in range(today_year, end - DIVIDEND_YEARS, -1):
        for market in ('sii', 'otc'):
            jobs.append(('t05st09sub', market, year))
    return jobs


def due(state, job, now, today_year):
    entry = state.get('|'.join(map(str, job)), {})
    if entry.get('status') != 'ok':
        return now >= entry.get('next_attempt', 0)
    age = FRESH['recent'] if job[2] >= today_year - 1 else FRESH['old']
    return now - entry.get('at', 0) >= age


def source(report, year, unit, basis, today, **extra):
    meta = {'url': mb.BASE + mb.PATHS[report], 'provenance': PROVENANCE[report], 'as_of': str(today),
            'period_start': f'{year}-01-01', 'period_end': f'{year}-12-31', 'unit': unit, 'basis': basis,
            'report': report}
    meta.update(extra)
    return meta


def observations(report, market, year, payload, today):
    """Map a parsed report to {code: {field: (value, source)}} for one year."""
    out = {}
    if report == 't163sb04':
        for code, row in payload.items():
            fields = {}
            if row['eps'] is not None:
                fields['eps'] = (row['eps'], source(report, year, 'TWD_PER_SHARE',
                                 'reported_full_year_EPS; cumulative_Q4', today, market=market))
            if row['revenue_thousand'] is not None and row['revenue_thousand'] >= 0:
                fields['revenue'] = (row['revenue_thousand'] * 1000, source(report, year, 'TWD',
                                     'reported_Q4_year_to_date', today, market=market,
                                     reported_unit='TWD_THOUSAND'))
            if fields:
                out[code] = fields
    elif report == 't51sb02':
        for code, row in payload.items():
            if row['roe_pct'] is not None:
                out[code] = {'roe_pct': (row['roe_pct'], source(report, year, 'PERCENT_POINTS',
                             'reported_annual_financial_analysis_ROE', today, market=market))}
    return out


def merge(document, year, fields, today, mismatches):
    """Fill absent fields only; never overwrite an existing official value."""
    rows = document.setdefault('rows', {})
    row = rows.setdefault(str(year), {})
    changed = False
    for field, (value, meta) in fields.items():
        old = row.get(field)
        if type(old) in (int, float):
            old_meta = row.get('field_sources', {}).get(field, {})
            if old_meta.get('provenance') == meta['provenance']:
                if abs(old - value) > 1e-9:  # Same report revised: follow the source.
                    row[field] = value
                    row.setdefault('field_sources', {})[field] = meta
                    changed = True
                continue
            tolerance = max(0.011, abs(old) * 0.001)
            if abs(old - value) > tolerance:
                mismatches.append(field)
            continue
        if not row:
            row.update({'currency': 'TWD', 'period_start': f'{year}-01-01', 'period_end': f'{year}-12-31',
                        'source_url': meta['url'], 'provenance': meta['provenance'], 'as_of': str(today)})
        row[field] = value
        row.setdefault('field_sources', {})[field] = meta
        changed = True
    return changed


def write(updates, allowed, today, db):
    """updates: {symbol: {year: {field: (value, source)}}}. Returns counters."""
    symbols = sorted(s for s in updates if s in allowed)
    written = filled = 0
    mismatches = []
    for at in range(0, len(symbols), 80):
        chunk = symbols[at:at + 80]
        keys = ['financial:official:' + s for s in chunk]
        current = db['get_many'](keys)
        out = {}
        for symbol, key in zip(chunk, keys):
            doc = copy.deepcopy(current.get(key) or {'rows': {}})
            changed = False
            for year, fields in updates[symbol].items():
                count = sum(1 for f in fields if type(doc.get('rows', {}).get(str(year), {}).get(f)) not in (int, float))
                if merge(doc, year, fields, today, mismatches):
                    changed = True
                    filled += count
            if changed:
                doc['updated_at'] = datetime.now(timezone.utc).isoformat()
                doc.setdefault('status', 'partial')
                out[key] = doc
        if out:
            db['put_many'](out)
            written += len(out)
    return {'documents_written': written, 'fields_filled': filled,
            'mismatches': {f: mismatches.count(f) for f in sorted(set(mismatches))}}


def dividend_updates(db, today_year, today):
    """Combine stored decision-year period lists into fiscal-year cash dividends."""
    end = today_year - 1
    updates = {}
    for market, suffix in (('sii', 'TW'), ('otc', 'TWO')):
        docs = db['get_many']([DIVIDEND_KEY.format(market=market, year=y)
                               for y in range(today_year, end - DIVIDEND_YEARS, -1)])
        stored = {int(k.rsplit(':', 1)[1]): v for k, v in docs.items() if isinstance(v, dict)}
        items = [item for doc in stored.values() for item in doc.get('items', [])]
        for code, years in mb.fiscal_year_dividends(items).items():
            for year, value in years.items():
                # Both announcement years (interim Y, annual/Q4 Y+1) must be on file.
                if not (end - DIVIDEND_YEARS < year <= end and year in stored and year + 1 in stored):
                    continue
                meta = source('t05st09sub', year, 'TWD_PER_SHARE', 'resolved_cash_dividend_for_fiscal_year',
                              today, market=market, periods=value['periods'], progress=value['progress'])
                updates.setdefault(code + '.' + suffix, {}).setdefault(year, {})['cash_dividend_per_share'] = (
                    value['cash_per_share'], meta)
    return updates


def run(seconds=600, max_requests=60, db=None, fetch=None, now=None, today=None, allowed=None, sleep=time.sleep):
    from app.services.freshness import local_now
    if db is None:
        from app.db import get, get_many, put, put_many, init_db, leased
        init_db()
        db = {'get': get, 'get_many': get_many, 'put': put, 'put_many': put_many, 'leased': leased}
    fetch = fetch or mb.download
    now = time.time() if now is None else now
    today = today or local_now().date()
    started = time.monotonic()
    result = {'requests': 0, 'parsed': {}, 'failures': [], 'state': 'finished', 'stop_reason': None}
    cooldown = db['get'](COOLDOWN_KEY, {}) or {}
    if now < cooldown.get('next_attempt', 0):
        return {**result, 'state': 'cooldown', 'stop_reason': 'source_cooldown'}
    if allowed is None:
        from app.services.market_coverage import verified_market_symbols
        allowed = set(verified_market_symbols(db['get'], now=now))
    if not allowed:
        return {**result, 'state': 'blocked_unverified_universe', 'stop_reason': 'no_symbols'}
    with db['leased'](LEASE_KEY, seconds + 120) as ok:
        if not ok:
            return {**result, 'state': 'busy', 'stop_reason': 'worker_busy'}
        state = db['get'](STATE_KEY, {}) or {}
        updates = {}
        for job in plan(today.year):
            if not due(state, job, now, today.year):
                continue
            if result['requests'] >= max_requests:
                result.update(state='limited', stop_reason='request_budget')
                break
            if time.monotonic() - started > seconds:
                result.update(state='limited', stop_reason='time_budget')
                break
            report, market, year = job
            label = '|'.join(map(str, job))
            if result['requests']:
                sleep(PAUSE_SECONDS)
            result['requests'] += 1
            try:
                html = fetch(report, market, year)
                if report == 't163sb04':
                    payload = mb.parse_income(html, market, year)
                elif report == 't51sb02':
                    payload = mb.parse_ratios(html, market, year)
                else:
                    payload = mb.parse_dividends(html, market)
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
                state[label] = {'status': 'failed', 'at': now, 'next_attempt': now + 6 * 3600}
                continue
            except (requests.RequestException, mb.ContractError, UnicodeDecodeError) as exc:
                result['failures'].append({'job': label, 'error': type(exc).__name__, 'detail': str(exc)[:80]})
                state[label] = {'status': 'failed', 'at': now, 'next_attempt': now + 6 * 3600,
                                'error': type(exc).__name__}
                continue
            suffix = 'TW' if market == 'sii' else 'TWO'
            if report == 't05st09sub':
                db['put'](DIVIDEND_KEY.format(market=market, year=year),
                          {'at': now, 'year': year, 'market': market, 'items': payload})
                count = len(payload)
            else:
                for code, fields in observations(report, market, year, payload, today).items():
                    updates.setdefault(code + '.' + suffix, {}).setdefault(year, {}).update(fields)
                count = len(payload)
            result['parsed'][label] = count
            state[label] = {'status': 'ok', 'at': now, 'count': count}
        # Always recombine: idempotent, and fills symbols that joined the universe later.
        for symbol, years in dividend_updates(db, today.year, today).items():
            for year, fields in years.items():
                updates.setdefault(symbol, {}).setdefault(year, {}).update(fields)
        result['written'] = write(updates, allowed, today, db) if updates else {
            'documents_written': 0, 'fields_filled': 0, 'mismatches': {}}
        result['outside_universe'] = sum(1 for s in updates if s not in allowed)
        db['put'](STATE_KEY, state)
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
        return {'get': lambda k, d=None: self.get(k, d), 'get_many': lambda keys: {k: self[k] for k in keys if k in self},
                'put': self.__setitem__, 'put_many': self.update, 'leased': leased}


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
    if result['state'] in ('failed',):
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
