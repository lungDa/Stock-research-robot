"""Fill annual EPS, ROE, revenue and cash dividends for the whole market from
MOPS summary reports (one request per report, market and year), free cash
flow inputs from the MOPS XBRL bulk archive (one ~130 MB zip per year), and
fiscal-year cash yields from resolved dividends and year-end exchange closes.

Per-stock MOPSFIN backfills are capped at 48 requests a Taipei day; one summary
request here covers ~1,000 companies. Values are only *filled* into
``financial:official:<symbol>`` rows: an existing official value is never
overwritten, and disagreements are counted for review instead.

Usage: python -m jobs.refresh_mops_bulk [--seconds 1200] [--max-requests 60]
"""
import argparse
import copy
import json
import re
import time
import zipfile
from datetime import datetime, timezone

import requests

from app.providers import mops_bulk as mb
from app.providers import mops_xbrl as mx
from app.providers import year_end_close as yc

STATE_KEY = 'mops_bulk:state'
COOLDOWN_KEY = 'mops_bulk:cooldown'
SNAPSHOT_KEY = 'mops_bulk:snap:{report}:{market}:{year}'
# Cash dividends paid from the XBRL archive, kept apart from the tifrs snapshot (which only
# promotes the FCF pair) and only checked against mopsfin for now: nothing reads them yet.
DIVIDEND_KEY = 'mops_bulk:dividends:{year}'
DIVIDEND_AUDIT_KEY = 'mops_bulk:dividend_audit:{year}'
# Full-year basic EPS from the XBRL archive: only a referee for disputed EPS, never written.
XBRL_EPS_KEY = 'mops_bulk:xbrl_eps:{year}'
AUDIT_MIN_COMPARED = 30
AUDIT_AGREE_SHARE = 0.95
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
FIELDS = ('eps', 'roe_pct', 'revenue', 'cash_dividend_per_share', 'operating_cash_flow',
          'capital_expenditure', 'cash_yield_pct')
PROVENANCE = {'t163sb04': 'MOPS_bulk_t163sb04', 't51sb02': 'MOPS_bulk_t51sb02',
              't05st09sub': 'MOPS_bulk_t05st09', 'tifrs': 'MOPS_bulk_tifrs', 'yield': 'MOPS_bulk_yield'}
SUFFIX = {'sii': 'TW', 'otc': 'TWO'}
FCF_YEARS = 5
YIELD_YEARS = 5
PAIR = ('operating_cash_flow', 'capital_expenditure')
# The field this job owns under each provenance; only those are ever revised or retracted.
OWN = {'eps': PROVENANCE['t163sb04'],
       'cash_dividend_per_share': PROVENANCE['t05st09sub'], 'cash_yield_pct': PROVENANCE['yield'],
       'operating_cash_flow': PROVENANCE['tifrs'], 'capital_expenditure': PROVENANCE['tifrs']}
YIELD_BASIS = 'resolved_fiscal_year_dividend / unadjusted_year_end_close'
# Stage 2 of the XBRL cash dividends paid (stage 1: shadow_dividends). Only a year listed here,
# whose accepted snapshot passed its audit against mopsfin, is written to financial:official:*
# under OWN provenance; it fills absent fields only and never touches cashflow:official (mopsfin).
# Rollback: move the year to WITHDRAW_DIVIDEND_YEARS; the next run removes exactly the values
# this job wrote (provenance-checked), nothing else.
DIVIDEND_FIELD = 'cash_dividends_paid'
PROMOTE_DIVIDEND_YEARS = (2025,)
WITHDRAW_DIVIDEND_YEARS = ()
OWN[DIVIDEND_FIELD] = PROVENANCE['tifrs']
# Each source host cools down on its own, so a blocked exchange never stops MOPS.
COOLDOWNS = {'mops': COOLDOWN_KEY, 'twse': COOLDOWN_KEY + ':twse', 'tpex': COOLDOWN_KEY + ':tpex'}
# Time kept free before a request starts: the request itself plus the write phase.
RESERVE = {'tifrs': mx.MAX_SECONDS + mx.PARSE_SECONDS, 'close': yc.MAX_SECONDS * 2}
XBRL_MATCH_SHARE = 0.5     # a yearly archive must cover at least half of the verified universe
CLOSE_SHARE = 0.8          # share of a close page's codes that must belong to the market
CLOSE_SCHEMA = 1


def source_of(report, market):
    if report == 'close':
        return 'twse' if market == 'sii' else 'tpex'
    return 'mops'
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
    for year in range(end, end - max(FCF_YEARS, YIELD_YEARS), -1):
        if year > end - FCF_YEARS:
            jobs.append(('tifrs', 'all', year))
        if year > end - YIELD_YEARS:
            jobs += [('close', 'sii', year), ('close', 'otc', year)]
    return jobs


def due(state, job, now, today_year):
    entry = state.get('|'.join(map(str, job)), {})
    if entry.get('status') != 'ok':
        return now >= entry.get('next_attempt', 0)
    # The latest fiscal year keeps changing (annual reports in March, AGM
    # dividends until mid-year); older years only for restatements.
    recent = job[2] >= today_year - 2 and job[0] != 'close'
    if job[0] == 'tifrs':
        recent = job[2] == today_year - 1
    age = FRESH['recent'] if recent else FRESH['old']
    return now - entry.get('at', 0) >= age


def source(report, year, unit, basis, as_of, url=None, **extra):
    meta = {'url': url or mb.BASE + mb.PATHS[report], 'provenance': PROVENANCE[report], 'as_of': as_of,
            'period_start': f'{year}-01-01', 'period_end': f'{year}-12-31', 'unit': unit, 'basis': basis,
            'report': report}
    meta.update(extra)
    return meta


def snapshot_data(report, market, year, html):
    """Parse one page into the compact snapshot that is stored and replayed."""
    if report in ('tifrs', 'close'):
        return html   # already parsed by its provider
    if report == 't163sb04':
        return mb.parse_income(html, market, year)
    if report == 't51sb02':
        return mb.parse_ratios(html, market, year)
    parsed = mb.parse_dividends(html, market, year)
    return {'final': mb.fiscal_year_dividends(parsed, year), 'rejected': sorted(parsed['rejected']),
            'codes': parsed['codes']}


def snapshot_codes(report, data):
    if report == 't05st09sub':
        return set(data['codes'])
    if report == 'tifrs':
        return set(data['pairs'])
    if report == 'close':
        return set(data['closes'])
    return set(data)


def accept(report, market, year, data, previous, ratios, allowed):
    """Decide whether a parsed page may replace the stored snapshot.

    Returns None when accepted, 'pending' when it cannot be checked yet, or a
    contract-error reason. A rejected page never replaces the last good one,
    so absence on a wrong, partial or foreign-market page cannot retract data."""
    codes = snapshot_codes(report, data)
    if len(codes) < MIN_CODES:
        return 'too few companies'
    if report == 'tifrs':
        # The archive also holds emerging-market and other filers, so the
        # check is how much of the verified universe it covers, not the reverse.
        if not isinstance(allowed, _AllCodes):
            matched = sum(1 for c in codes if f'{c}.TW' in allowed or f'{c}.TWO' in allowed)
            if matched < XBRL_MATCH_SHARE * len(allowed):
                return f'archive covers too little of the universe ({matched}/{len(allowed)})'
        if previous and isinstance(previous.get('pairs'), dict):
            if len(codes) < KEEP_SHARE * len(previous['pairs']):
                return 'archive shrank against the previous snapshot'
        return None
    if report == 'close':
        day = str(data.get('date', ''))
        if not (day.startswith(f'{year}-12-') and day >= f'{year}-12-20'):
            return 'close date is not the year-end session'
        # A short page would withdraw yields of every missing company.
        if previous and isinstance(previous.get('closes'), dict):
            if len(codes) < KEEP_SHARE * len(previous['closes']):
                return 'close page shrank against the previous snapshot'
        if not isinstance(allowed, _AllCodes):
            inside = sum(1 for c in codes if f'{c}.{SUFFIX[market]}' in allowed)
            if inside < CLOSE_SHARE * len(codes):
                return f'companies do not match the market registry ({inside}/{len(codes)})'
        return None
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
    elif report == 'tifrs':
        for code, row in data.get('pairs', {}).items():
            common = dict(url=mx.url(year), filing=row['filing'], context=row['context'],
                          statement_scope=row['scope'], industry=row['industry'])
            out[code] = {
                'operating_cash_flow': (row['ocf'], source(
                    report, year, 'TWD', 'reported_full_year_cash_flow_statement', as_of,
                    concept=mx.OCF.split(':', 1)[1], **common)),
                'capital_expenditure': (row['capex'], source(
                    report, year, 'TWD', 'reported_full_year_purchase_of_ppe', as_of,
                    concept=mx.CAPEX[0].split(':', 1)[1], **common)),
            }
    elif report == 't05st09sub':
        for code, value in data.get('final', {}).items():
            out[code] = {'cash_dividend_per_share': (value['cash_per_share'], source(
                report, year, 'TWD_PER_SHARE', 'resolved_cash_dividend_for_fiscal_year', as_of,
                market=market, periods=value['periods'], progress=value['progress']))}
    return out


def yields(market, year, dividend, close):
    """{code: {'cash_yield_pct': (value, source)}} from one fiscal year's resolved
    dividends and that calendar year's last-session closes (same market)."""
    out = {}
    closes = close['data']['closes']
    day = close['data']['date']
    for code, value in dividend['data'].get('final', {}).items():
        price = closes.get(code)
        cps = value.get('cash_per_share')
        if type(price) not in (int, float) or price <= 0 or type(cps) not in (int, float) or cps < 0:
            continue
        meta = source('yield', year, 'PERCENT_POINTS', 'resolved_fiscal_year_dividend_over_year_end_close',
                      dividend.get('as_of', ''), url=mb.BASE + mb.PATHS['t05st09sub'], market=market,
                      dividend_basis='resolved_cash_dividend_for_fiscal_year', yield_basis=YIELD_BASIS,
                      price_date=day, price_source=yc.SOURCE[market],
                      price_url=yc.TWSE_URL if market == 'sii' else yc.TPEX_URL,
                      cash_dividend_per_share=cps, unadjusted_close=price,
                      dividend_as_of=dividend.get('as_of', ''), price_as_of=close.get('as_of', ''))
        out[code] = {'cash_yield_pct': (round(cps / price * 100, 6), meta)}
    return out


def market_map(snapshots, allowed):
    """code -> suffix for filings that name no market (the XBRL archive)."""
    if not isinstance(allowed, _AllCodes):
        out = {}
        for symbol in allowed:
            code, suffix = symbol.rsplit('.', 1)
            out[code] = None if code in out else suffix   # listed in both: ambiguous
        return out
    # Dry run: exchanges' own year-end close lists say which market a code trades on.
    out = {}
    for (report, market, year), snap in sorted(snapshots.items(), key=lambda kv: kv[0][2]):
        if report == 'close':
            for code in snap.get('data', {}).get('closes', {}):
                out[code] = SUFFIX[market] if out.get(code, SUFFIX[market]) == SUFFIX[market] else None
    return out


# Two official MOPS summaries print full-year EPS (t163sb04 income, t51sb02 ratios). Where they
# disagree for a company neither is trusted: its t163sb04 EPS is not written (and ours is
# withdrawn) until the pages agree or another source settles it. 2025: 14 of 1,971 differ.
EPS_TOLERANCE = 0.011


class _AllExcept(frozenset):
    """Keep set for a retraction: every code except the listed ones."""

    def __contains__(self, code):
        return not frozenset.__contains__(self, code)


def eps_disputes(snapshots):
    """{(market, year): {code: (income_eps, ratio_eps)}} where both pages print a value."""
    out = {}
    for (report, market, year), snap in snapshots.items():
        if report != 't163sb04':
            continue
        ratios = (snapshots.get(('t51sb02', market, year)) or {}).get('data') or {}
        found = {}
        for code, row in (snap.get('data') or {}).items():
            mine, other = row.get('eps'), (ratios.get(code) or {}).get('eps')
            if mine is not None and other is not None and abs(mine - other) > EPS_TOLERANCE:
                found[code] = (mine, other)
        out[(market, year)] = found
    return out


def store_xbrl_eps(year, eps, db, now, today):
    """Keep the archive's EPS as its own snapshot (same size guards as dividends)."""
    if not isinstance(eps, dict):
        return {'status': 'no_eps'}
    key = XBRL_EPS_KEY.format(year=year)
    previous = (db['get'](key, {}) or {}).get('data') or {}
    if len(eps) < MIN_CODES:
        return {'status': 'too_few', 'codes': len(eps)}
    if previous and len(eps) < KEEP_SHARE * len(previous):
        return {'status': 'shrank', 'codes': len(eps), 'previous': len(previous)}
    db['put'](key, {'schema': 1, 'at': now, 'as_of': str(today), 'data': eps})
    return {'status': 'stored', 'codes': len(eps)}


def adjudicate_eps(disputes, db, rejected_years=()):
    """Which page the XBRL annual report agrees with, for every disputed company.

    Returns {'market:year': {'income': [...], 'ratio': [...], 'both': [...], 'neither': [...],
    'no_xbrl': [...], 'xbrl_refresh_rejected': [...]}} with company codes only, plus the referee
    snapshot's as_of. A year whose archive refresh was rejected in this run gets no verdict: the
    older snapshot may predate a restatement. Report only: nothing is written yet."""
    years = sorted({year for (_market, year), found in disputes.items() if found})
    snaps = {}
    for year in years:
        snap = db['get'](XBRL_EPS_KEY.format(year=year), {}) or {}
        snaps[year] = (snap.get('data'), snap.get('as_of')) if snap.get('schema') == 1 else (None, None)
    out = {}
    for (market, year), found in sorted(disputes.items()):
        if not found:
            continue
        verdict = {'income': [], 'ratio': [], 'both': [], 'neither': [], 'no_xbrl': [], 'xbrl_refresh_rejected': []}
        data, as_of = snaps.get(year, (None, None))
        for code, (income, ratio) in sorted(found.items()):
            if year in rejected_years:
                verdict['xbrl_refresh_rejected'].append(code)
                continue
            item = (data or {}).get(code)
            value = item.get('eps') if isinstance(item, dict) else None
            if not isinstance(value, (int, float)):
                verdict['no_xbrl'].append(code)
                continue
            near_income = abs(value - income) <= EPS_TOLERANCE
            near_ratio = abs(value - ratio) <= EPS_TOLERANCE
            verdict['both' if near_income and near_ratio else 'income' if near_income
                    else 'ratio' if near_ratio else 'neither'].append(code)
        out[f'{market}:{year}'] = {k: v for k, v in verdict.items() if v}
        if data is not None and year not in rejected_years:
            out[f'{market}:{year}']['xbrl_as_of'] = as_of
    return out


def collect(snapshots, allowed=None):
    """Replay stored snapshots into per-symbol updates and per-field retractions.

    ``retract[(suffix, year, field)]`` is the set of codes a verified snapshot
    still supports; this job's own value of that field is withdrawn for every
    other code. A field without a verified snapshot has no entry: absence of a
    download never withdraws anything."""
    updates = {}
    retract = {}
    markets = market_map(snapshots, allowed if allowed is not None else _AllCodes())
    disputes = eps_disputes(snapshots)
    for (report, market, year), snap in snapshots.items():
        as_of = snap.get('as_of', '')
        data = snap.get('data', {})
        if report == 'close':
            continue
        seen = set()
        disputed = disputes.get((market, year), {}) if report == 't163sb04' else {}
        if report == 't163sb04' and ('t51sb02', market, year) in snapshots:
            # Only a company whose two pages disagree loses our EPS; absence never does.
            retract[(SUFFIX[market], year, 'eps')] = _AllExcept(disputed)
        for code, fields in observations(report, market, year, data, as_of).items():
            suffix = SUFFIX[market] if market in SUFFIX else markets.get(code)
            if not suffix:
                continue
            if code in disputed:
                fields = {f: v for f, v in fields.items() if f != 'eps'}
                if not fields:
                    continue
            updates.setdefault(code + '.' + suffix, {}).setdefault(year, {}).update(fields)
            seen.add((suffix, code))
        if report == 't05st09sub':
            # A fresh fiscal-year snapshot without a final full-year value for a
            # company withdraws any value this job wrote earlier for that year.
            suffix = SUFFIX[market]
            retract.setdefault((suffix, year, 'cash_dividend_per_share'), set()).update(c for _, c in seen)
            close = snapshots.get(('close', market, year))
            if close:
                # Only with both inputs verified may a missing yield withdraw ours.
                retract.setdefault((suffix, year, 'cash_yield_pct'), set())
                for code, fields in yields(market, year, snap, close).items():
                    updates.setdefault(code + '.' + suffix, {}).setdefault(year, {}).update(fields)
                    retract[(suffix, year, 'cash_yield_pct')].add(code)
        elif report == 'tifrs':
            for suffix in SUFFIX.values():
                codes = {c for s_, c in seen if s_ == suffix}
                for field in PAIR:
                    retract.setdefault((suffix, year, field), set()).update(codes)
    return updates, retract


def shadow_dividends(year, dividends, allowed, db, now, today):
    """Keep the archive's cash dividends paid as their own accepted snapshot and compare them
    with mopsfin's per-company values (cashflow:official). Counts only; writes no financial row.

    A smaller archive than the last accepted one (below KEEP_SHARE) is not promoted, so a
    partial download can never later withdraw values."""
    if not isinstance(dividends, dict):
        return {'status': 'no_dividends'}
    key = DIVIDEND_KEY.format(year=year)
    previous = (db['get'](key, {}) or {}).get('data') or {}
    if len(dividends) < MIN_CODES:
        return {'status': 'too_few', 'codes': len(dividends)}
    if previous and len(dividends) < KEEP_SHARE * len(previous):
        return {'status': 'shrank', 'codes': len(dividends), 'previous': len(previous)}
    out = {'status': 'stored', 'codes': len(dividends), **audit_dividends(year, dividends, allowed, db)}
    # Snapshot and its verdict together: never a new snapshot next to an older verdict.
    db['put_many']({key: {'schema': 1, 'at': now, 'as_of': str(today), 'data': dividends},
                    DIVIDEND_AUDIT_KEY.format(year=year): {'at': now, **out}})
    return out


def audit_dividends(year, dividends, allowed, db):
    """Agreement with mopsfin, by concept. mopsfin stores TWD thousands x 1000 as a positive
    outflow, so a difference up to 1,000 TWD or 1% counts as agreement."""
    if isinstance(allowed, _AllCodes):
        return {'verdict': 'insufficient', 'compared': 0}
    markets = market_map({}, allowed)
    symbols = {code: f'{code}.{markets[code]}' for code in dividends if markets.get(code)}
    keys = ['cashflow:official:' + s for s in symbols.values()]
    docs = {}
    for at in range(0, len(keys), 80):
        docs.update(db['get_many'](keys[at:at + 80]))
    by_concept = {}
    for code, symbol in symbols.items():
        row = (docs.get('cashflow:official:' + symbol) or {}).get('rows', {}).get(str(year)) or {}
        theirs = row.get('cash_dividends_paid')
        if type(theirs) not in (int, float) or row.get('currency') not in (None, 'TWD'):
            continue
        ours = dividends[code]['paid']
        concept = 'operating' if str(dividends[code].get('concept', '')).endswith('OperatingActivities') else 'financing'
        bucket = by_concept.setdefault(concept, {'compared': 0, 'agree': 0, 'zero_mismatch': 0, 'disagree': 0})
        bucket['compared'] += 1
        if abs(ours - theirs) <= max(1000, 0.01 * max(abs(ours), abs(theirs))):
            bucket['agree'] += 1
        elif (ours == 0) != (theirs == 0):
            bucket['zero_mismatch'] += 1
        else:
            bucket['disagree'] += 1
    compared = sum(b['compared'] for b in by_concept.values())
    agree = sum(b['agree'] for b in by_concept.values())
    if compared < AUDIT_MIN_COMPARED:
        verdict = 'insufficient'
    else:
        # Every concept with enough comparisons must agree on its own, not only pooled.
        verdict = 'pass' if agree >= AUDIT_AGREE_SHARE * compared and all(
            b['agree'] >= AUDIT_AGREE_SHARE * b['compared'] for b in by_concept.values()
            if b['compared'] >= 10) else 'fail'
    return {'verdict': verdict, 'compared': compared, 'agree': agree, 'by_concept': by_concept}


def dividend_promotion(db, allowed, promote=None, withdraw=None):
    """(updates, retract, report) for cash dividends paid, built only from an accepted dividend
    snapshot whose stored audit passed. Held years write nothing and withdraw nothing; a withdrawn
    year removes every value of ours for that year."""
    from app.services.bulk_dividends import BASIS
    promote = PROMOTE_DIVIDEND_YEARS if promote is None else promote
    withdraw = WITHDRAW_DIVIDEND_YEARS if withdraw is None else withdraw
    updates, retract, report = {}, {}, {}
    for year in withdraw:
        for suffix in SUFFIX.values():
            retract[(suffix, year, DIVIDEND_FIELD)] = set()
        report[str(year)] = 'withdrawn'
    if isinstance(allowed, _AllCodes):
        return updates, retract, report     # Dry run: no verified universe, no promotion.
    markets = market_map({}, allowed)
    for year in promote:
        if year in withdraw:
            continue
        audit = db['get'](DIVIDEND_AUDIT_KEY.format(year=year), {}) or {}
        snap = db['get'](DIVIDEND_KEY.format(year=year), {}) or {}
        data = snap.get('data') if snap.get('schema') == 1 else None
        if audit.get('verdict') != 'pass':
            report[str(year)] = 'held:' + str(audit.get('verdict') or 'no_audit')
            continue
        if not isinstance(data, dict) or len(data) < MIN_CODES or audit.get('codes') != len(data) \
                or type(snap.get('at')) not in (int, float) or audit.get('at') != snap.get('at'):
            report[str(year)] = 'held:snapshot_mismatch'   # Verdict and snapshot must be one write.
            continue
        # Only a concept that passed on its own (>=10 comparisons, AUDIT_AGREE_SHARE) is promoted:
        # 2025 passed 334/334 on financing with no operating comparison, so operating waits.
        concepts = {name for name, bucket in (audit.get('by_concept') or {}).items()
                    if isinstance(bucket, dict) and bucket.get('compared', 0) >= 10
                    and bucket.get('agree', 0) >= AUDIT_AGREE_SHARE * bucket['compared']}
        names = {'financing': 'DividendsPaidClassifiedAsFinancingActivities',
                 'operating': 'DividendsPaidClassifiedAsOperatingActivities'}
        allowed_concepts = {names[c] for c in concepts if c in names}
        kept = {suffix: set() for suffix in SUFFIX.values()}
        skipped = 0
        for code, item in data.items():
            suffix = markets.get(code)
            paid = item.get('paid') if isinstance(item, dict) else None
            ok = (suffix and type(paid) is int and paid >= 0 and item.get('signed') == -paid
                  and item.get('concept') in allowed_concepts and item.get('context')
                  and re.fullmatch(rf'tifrs-fr\d-m\d-[a-z]+-cr-{re.escape(code)}-{year}Q4\.html',
                                   str(item.get('filing', ''))))
            if not ok:
                skipped += 1
                continue
            meta = {'url': mx.url(year), 'provenance': OWN[DIVIDEND_FIELD], 'as_of': snap.get('as_of', ''),
                    'period_start': f'{year}-01-01', 'period_end': f'{year}-12-31', 'unit': 'TWD',
                    'basis': BASIS, 'report': 'tifrs', 'concept': item['concept'], 'context': item['context'],
                    'filing': item['filing'], 'signed': item['signed'], 'statement_scope': 'cr',
                    'audit': {'compared': audit.get('compared'), 'agree': audit.get('agree')}}
            updates.setdefault(f'{code}.{suffix}', {}).setdefault(year, {})[DIVIDEND_FIELD] = (paid, meta)
            kept[suffix].add(code)
        for suffix, codes in kept.items():
            retract[(suffix, year, DIVIDEND_FIELD)] = codes
        report[str(year)] = {'state': 'promoted', 'codes': sum(map(len, kept.values())), 'skipped': skipped}
    return updates, retract, report


def merge_pair(row, fields, counters):
    """Write the free-cash-flow inputs only as a pair from one filing.

    Returns (changed, remaining_fields)."""
    if not any(f in fields for f in PAIR):
        return False, fields
    rest = {k: v for k, v in fields.items() if k not in PAIR}
    if not all(f in fields for f in PAIR):
        return False, rest
    if any(row.get(f) is not None and type(row.get(f)) not in (int, float) for f in PAIR):
        counters['incomparable'] += 1   # Something else is stored there: never replace it.
        return False, rest
    sources = row.setdefault('field_sources', {})
    present = [f for f in PAIR if type(row.get(f)) in (int, float)]
    own = [f for f in present if sources.get(f, {}).get('provenance') == OWN[f]]
    if present and len(own) != len(present):
        # Another source holds one or both: never splice. A half-pair of ours
        # next to a foreign value is withdrawn so no mixed FCF can be derived.
        if own:
            counters['pair_conflicts'] += 1
            for f in own:
                del row[f]
                del sources[f]
            return True, rest
        return False, rest
    new = {f: fields[f] for f in PAIR}
    if len(own) == len(PAIR) and all(
            row[f] == new[f][0] and sources[f].get('filing') == new[f][1].get('filing') for f in PAIR):
        return False, rest
    if present:
        counters['revised'] += 1
    else:
        counters['filled'] += 2
    if not any(k for k in row if k != 'field_sources'):
        meta = new[PAIR[0]][1]
        row.update({'currency': 'TWD', 'period_start': meta['period_start'], 'period_end': meta['period_end'],
                    'source_url': meta['url'], 'provenance': meta['provenance'], 'as_of': meta['as_of']})
    for f in PAIR:
        row[f] = new[f][0]
        sources[f] = new[f][1]
    return True, rest


def merge(document, year, fields, retract, counters):
    """Fill absent fields; follow revisions of our own report; never overwrite
    another source. ``retract`` lists our own fields the source no longer supports."""
    for key in ('pair_conflicts',):
        counters.setdefault(key, 0)
    rows = document.setdefault('rows', {})
    row = rows.setdefault(str(year), {})
    if row.get('currency') not in (None, 'TWD') or row.get('period_end') not in (None, f'{year}-12-31'):
        counters['incomparable'] += 1   # another currency or fiscal calendar: never touch
        return False
    changed = False
    sources = row.setdefault('field_sources', {})
    for field in retract:
        if sources.get(field, {}).get('provenance') == OWN.get(field) and field in row:
            del row[field]
            del sources[field]
            if field == DIVIDEND_FIELD:
                row.pop(DIVIDEND_FIELD + '_basis', None)
            counters['retracted'] += 1
            changed = True
    pair_changed, fields = merge_pair(row, fields, counters)
    changed = changed or pair_changed
    sources = row.setdefault('field_sources', {})
    for field, (value, meta) in fields.items():
        old = row.get(field)
        if old is not None and type(old) not in (int, float):
            counters['incomparable'] += 1   # Something else is stored there: never replace it.
            continue
        if type(old) in (int, float):
            old_meta = sources.get(field, {})
            if old_meta.get('provenance') == meta['provenance']:
                stale = old_meta.get('as_of') != meta['as_of']
                if field == 'cash_yield_pct':
                    # Derived: rewrite only when an input changed, not on every re-check.
                    stale = any(old_meta.get(k) != meta.get(k) for k in
                                ('price_date', 'unadjusted_close', 'cash_dividend_per_share'))
                if abs(old - value) > 1e-9 or stale:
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
    if sources.get(DIVIDEND_FIELD, {}).get('provenance') == OWN[DIVIDEND_FIELD] and DIVIDEND_FIELD in row:
        from app.services.bulk_dividends import ROW_BASIS
        if row.get(DIVIDEND_FIELD + '_basis') != ROW_BASIS:
            row[DIVIDEND_FIELD + '_basis'] = ROW_BASIS   # Value, source and basis move together.
            changed = True
    if not sources:
        row.pop('field_sources', None)
    if not row:
        rows.pop(str(year), None)
    return changed


def write(updates, retract, allowed, db, seconds=WRITE_SECONDS, clock=time.monotonic, renew=lambda: True,
          commit=None):
    """Field-level merge into financial:official:*. Returns counters.

    Stops before the 180 s shared lease can lapse; replay makes the rest of
    the work idempotent for the next run."""
    counters = {'documents_written': 0, 'filled': 0, 'revised': 0, 'retracted': 0,
                'incomparable': 0, 'pair_conflicts': 0, 'mismatches': {}, 'complete': True}
    deadline = clock() + seconds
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
            rows = doc.get('rows', {})
            years = set(updates.get(symbol, {})) | {y for (m, y, f) in retract
                                                     if m == suffix and str(y) in rows}
            changed = False
            for year in sorted(years):
                fields = updates.get(symbol, {}).get(year, {})
                gone = [f for (m, y, f), codes in retract.items()
                        if m == suffix and y == year and code not in codes]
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


class _Budget(Exception):
    """The request or time budget of this run is spent."""


def run(seconds=1200, max_requests=60, db=None, fetch=None, now=None, today=None, allowed=None, sleep=time.sleep,
        fetch_xbrl=None, fetch_close=None, reports=None):
    """``fetch`` serves the MOPS summary pages. The XBRL archive and year-end
    closes use ``fetch_xbrl(year)`` and ``fetch_close(market, day)``; when a
    caller injects ``fetch`` alone (tests), those two job kinds are not run."""
    if db is None:
        from app.db import get, get_many, put, put_many, init_db, leased, owned_lease, renew_lease, put_many_leased
        init_db()
        db = {'get': get, 'get_many': get_many, 'put': put, 'put_many': put_many, 'leased': leased,
              'owned_lease': owned_lease, 'renew_lease': renew_lease, 'put_many_leased': put_many_leased}
    if today is None:
        from app.services.freshness import local_now
        today = local_now().date()
    extended = fetch is None or fetch_xbrl is not None or fetch_close is not None
    fetch = fetch or mb.download
    if extended:
        fetch_xbrl = fetch_xbrl or mx.fetch
        fetch_close = fetch_close or yc.fetch_day
    now = time.time() if now is None else now
    started = time.monotonic()
    result = {'requests': 0, 'parsed': {}, 'failures': [], 'contract_errors': 0,
              'state': 'finished', 'stop_reason': None}
    enabled = ('mops', 'twse', 'tpex') if extended else ('mops',)

    def cooled():
        return {name for name in enabled
                if now < (db['get'](COOLDOWNS[name], {}) or {}).get('next_attempt', 0)}

    if len(cooled()) == len(enabled):
        return {**result, 'state': 'cooldown', 'stop_reason': 'source_cooldown'}
    if allowed is None:
        from app.services.market_coverage import verified_market_symbols
        allowed = set(verified_market_symbols(db['get'], now=now))
    if not allowed:
        return {**result, 'state': 'blocked_unverified_universe', 'stop_reason': 'no_symbols'}
    with db['leased'](LEASE_KEY, seconds + 180) as ok:
        if not ok:
            return {**result, 'state': 'busy', 'stop_reason': 'worker_busy'}
        # Another runner may have cooled a source between the check and the lease.
        cooling = cooled()
        if len(cooling) == len(enabled):
            return {**result, 'state': 'cooldown', 'stop_reason': 'source_cooldown'}
        state = db['get'](STATE_KEY, {}) or {}
        jobs = [job for job in plan(today.year) if (extended or job[0] not in ('tifrs', 'close'))
                and (reports is None or job[0] in reports)]

        starved = set()

        def cool(name, reason, label):
            db['put'](COOLDOWNS[name], {'next_attempt': now + 86400, 'reason': reason, 'job': label})
            cooling.add(name)
            result.update(state='cooldown', stop_reason='source_cooldown')

        def check_budget(report):
            if result['requests'] >= max_requests:
                raise _Budget('request_budget')
            # Reserve one full request and the write phase inside the budget.
            reserve = RESERVE.get(report, mb.MAX_SECONDS)
            if time.monotonic() - started > max(0, seconds - reserve - WRITE_SECONDS):
                raise _Budget('time_budget')

        def probe(market, day):
            # Every HTTP request of the year-end search counts and is paced.
            check_budget('close')
            if result['requests']:
                sleep(PAUSE_SECONDS)
            result['requests'] += 1
            return fetch_close(market, day)

        for job in jobs:
            report, market, year = job
            source_name = source_of(report, market)
            if source_name in cooling or report in starved or not due(state, job, now, today.year):
                continue
            label = '|'.join(map(str, job))
            try:
                if report == 'close':
                    data = yc.year_end(market, year, fetch=probe, sleep=lambda s: None)
                else:
                    check_budget(report)
                    if result['requests']:
                        sleep(PAUSE_SECONDS)
                        check_budget(report)   # checked again after the pause
                    result['requests'] += 1
                    raw = fetch_xbrl(year) if report == 'tifrs' else fetch(report, market, year)
                    data = snapshot_data(report, market, year, raw)
            except _Budget as spent:
                result.update(state='limited', stop_reason=str(spent))
                if str(spent) == 'request_budget':
                    break
                # Too little time left for this kind of request; smaller ones may still fit.
                starved.add(report)
                continue
            except (mb.SourceBlocked, yc.SourceBlocked) as exc:
                result['failures'].append({'job': label, 'error': 'blocked'})
                cool(source_name, str(exc)[:80], label)
                continue
            except requests.HTTPError as exc:
                code = getattr(exc.response, 'status_code', None)
                result['failures'].append({'job': label, 'error': f'http_{code}'})
                if code in (401, 403, 429):
                    cool(source_name, f'http_{code}', label)
                    continue
                state[label] = {**state.get(label, {}), 'status': 'failed', 'last_attempt': now,
                                'next_attempt': now + 6 * 3600}
                continue
            except (requests.RequestException, mb.ContractError, UnicodeDecodeError, ValueError,
                    TimeoutError, zipfile.BadZipFile, OSError) as exc:
                # A changed layout (contract) is real breakage; the rest is retried.
                if isinstance(exc, (mb.ContractError, ValueError)) and not isinstance(
                        exc, (requests.RequestException, UnicodeDecodeError, json.JSONDecodeError)):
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
            audit = {}
            if report == 'tifrs':
                try:
                    shadow = shadow_dividends(year, data.get('dividends'), allowed, db, now, today)
                except Exception as exc:   # The shadow check must never stop the FCF refresh.
                    shadow = {'status': 'error', 'error': type(exc).__name__}
                result.setdefault('dividend_audit', {})[str(year)] = shadow
                try:
                    eps_shadow = store_xbrl_eps(year, data.get('eps'), db, now, today)
                except Exception as exc:   # Never stop the FCF refresh either.
                    eps_shadow = {'status': 'error', 'error': type(exc).__name__}
                result.setdefault('xbrl_eps', {})[str(year)] = eps_shadow
                # Dividends paid are kept apart (shadow_dividends above); the stored tifrs
                # snapshot stays exactly as before.
                audit = {k: v for k, v in data.get('stats', {}).items() if k.startswith('dividend')}
                data = {k: v for k, v in data.items() if k not in ('dividends', 'eps')}
                data['stats'] = {k: v for k, v in data.get('stats', {}).items() if k not in audit}
            db['put'](key, {'schema': SCHEMA, 'at': now, 'as_of': str(today), 'data': data})
            count = len(snapshot_codes(report, data)) if report in ('tifrs', 'close') else (
                len(data['final']) if report == 't05st09sub' else len(data))
            result['parsed'][label] = count
            if report == 'tifrs':
                result.setdefault('xbrl', {})[str(year)] = {**data.get('stats', {}), **audit}
            state[label] = {'status': 'ok', 'at': now, 'count': count}
        db['put'](STATE_KEY, state)
        keys = [SNAPSHOT_KEY.format(report=r, market=m, year=y) for r, m, y in jobs]
        stored = {}
        for at in range(0, len(keys), 40):
            stored.update(db['get_many'](keys[at:at + 40]))
        snapshots = {job: stored[key] for job, key in zip(jobs, keys)
                     if isinstance(stored.get(key), dict) and stored[key].get('schema') == SCHEMA}
        result['snapshots'] = len(snapshots)
        updates, retract = collect(snapshots, allowed)
        # Company codes are public; values stay out of the log.
        disputes = eps_disputes(snapshots)
        result['eps_disputed'] = {f'{market}:{year}': sorted(found)
                                  for (market, year), found in sorted(disputes.items()) if found}
        try:
            rejected = {int(y) for y, v in result.get('xbrl_eps', {}).items() if v.get('status') != 'stored'}
            rejected |= {int(f['job'].rsplit('|', 1)[1]) for f in result['failures'] if f['job'].startswith('tifrs|')}
            result['eps_adjudication'] = adjudicate_eps(disputes, db, rejected)
        except Exception as exc:   # A report; never stops the write below.
            result['eps_adjudication'] = {'error': type(exc).__name__}
        result['outside_universe'] = sum(1 for s in updates if s not in allowed)
        try:
            extra, gone, result['dividend_promotion'] = dividend_promotion(db, allowed)
        except Exception as exc:   # Never stop the other fields' write.
            extra, gone, result['dividend_promotion'] = {}, {}, {'error': type(exc).__name__}
        for symbol, years in extra.items():
            for year, fields in years.items():
                updates.setdefault(symbol, {}).setdefault(year, {}).update(fields)
        retract.update(gone)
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


def dry_run_summary(store, years, today=None):
    from app.services.v26_coverage_adapter import from_documents
    counts = {}
    for key, doc in store.items():
        if not key.startswith('financial:official:'):
            continue
        for year, row in doc.get('rows', {}).items():
            for field in FIELDS:
                if type(row.get(field)) in (int, float):
                    counts.setdefault(field, {}).setdefault(year, 0)
                    counts[field][year] += 1
    # What the six-factor coverage audit would actually accept from these rows.
    if today is None:
        from app.services.freshness import local_now
        today = local_now().date()
    audit_day = today
    six = {}
    symbols = sorted(k.split(':', 2)[2] for k in store if k.startswith('financial:official:'))
    for symbol in symbols:
        try:
            result = from_documents(symbol, {'financial:official:' + symbol: store['financial:official:' + symbol]},
                                    today=audit_day)
        except ValueError:
            continue
        for field, gaps in result['missing_years'].items():
            entry = six.setdefault(field, {'known': 0, 'expected': 0})
            expected = {'revenue_cagr': 1, 'cash_dividend_years': 10}.get(field, 5)
            entry['expected'] += expected
            entry['known'] += expected - len(gaps)
    samples = {s: store.get('financial:official:' + s, {}).get('rows', {}) for s in ('2330.TW', '6488.TWO', '2884.TW')}
    samples = {s: {y: {f: r.get(f) for f in FIELDS if f in r} for y, r in rows.items()} for s, rows in samples.items()}
    return {'symbols': len(symbols), 'field_year_counts': counts, 'six_factor_accepted': six,
            'samples': samples}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--seconds', type=int, default=1200)
    parser.add_argument('--max-requests', type=int, default=60)
    parser.add_argument('--dry-run', action='store_true', help='fetch and parse only; never touch the database')
    parser.add_argument('--reports', default='', help='dry run only: comma-separated report kinds to run')
    args = parser.parse_args()
    if args.dry_run:
        from datetime import date
        store = MemoryDB()
        reports = set(filter(None, args.reports.split(','))) or None
        unknown = (reports or set()) - {r for r, _, _ in plan(date.today().year)}
        if unknown:
            parser.error(f'unknown report(s): {",".join(sorted(unknown))}')
        result = run(seconds=args.seconds, max_requests=args.max_requests, db=store.as_db(),
                     today=date.today(), allowed=_AllCodes(), reports=reports)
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
