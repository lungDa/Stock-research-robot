"""Conservative, resumable V2.6 market data coverage and priority snapshot.

Coverage here is a *diagnostic* for three annual source fields, NOT the
six-factor verified completeness required to activate the 95% night gate.
"""
import math
import os
import re
import time
from app.db import get, get_many, put, put_many, init_db, is_query_timeout
from app.services.freshness import local_now
from app.services.data_queue import prioritize_missing
from app.services.v26_coverage_adapter import from_documents, PREFIXES
from app.services.market_coverage import verified_market_symbols
from app.services.rolling_coverage import accumulate

FIELDS = ('eps', 'roe_pct', 'cash_dividends_paid')
PREFIX_KEYS = ('financial:official:', 'annual:shared:', 'eps:official:',
               'cashflow:official:', 'quote:')
# get_many() accepts at most 80 keys: 16 symbols x 5 prefixes = one round trip.
SYMBOLS_PER_READ = 80 // len(PREFIX_KEYS)
# One read may take at most this long, and never past the audit deadline.
READ_SECONDS = 20.0
# After the audit deadline: cash-sample check, history read and the final
# write share this window. The workflow step timeout leaves room beyond it
# for connection set-up (pool_timeout 5 s, connect_timeout 5 s).
PUBLISH_SECONDS = 40.0
WRITE_SECONDS = 25.0


class BudgetSpent(Exception):
    """The audit budget ran out or PostgreSQL cancelled a read at its limit."""


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def inspect(symbol, docs, years):
    annual = docs.get('financial:official:' + symbol, {}).get('rows', {})
    shared = docs.get('annual:shared:' + symbol, {}).get('rows', {})
    eps = docs.get('eps:official:' + symbol, {}).get('rows', {})
    cash = docs.get('cashflow:official:' + symbol, {}).get('rows', {})
    found = 0
    missing = []
    for year in years:
        key = str(year)
        for field in FIELDS:
            sources = (annual.get(key, {}), shared.get(key, {}))
            if field == 'eps':
                sources += (eps.get(key, {}),)
            if field == 'cash_dividends_paid':
                sources += (cash.get(key, {}),)
            if any(number(row.get(field)) for row in sources if isinstance(row, dict)):
                found += 1
            else:
                missing.append(f'{year}:{field}')
    return {'known': found, 'expected': len(years) * len(FIELDS),
            'coverage': round(found / (len(years) * len(FIELDS)), 4),
            'missing': missing}


def batch_size(value, total):
    if str(value).strip().lower() == 'all':
        return max(1, total)
    try:
        return max(20, min(int(value), max(1, total)))
    except (TypeError, ValueError):
        return 80


def daily_history(previous, rolling_summary, today, keep=60, full_pass=True):
    """Keep one fixed-denominator point per Taipei day for trend tracking.

    Only a pass that audited every symbol of a verified universe is recorded,
    so the series never mixes rotating samples with whole-market figures.
    """
    rows = [r for r in (previous or {}).get('days', []) if isinstance(r, dict)]
    # Only this run's own whole-universe pass may write today's point; a
    # rotating sample (even with recent observations) leaves history as is.
    if full_pass and rolling_summary.get('market_complete') and rolling_summary.get('universe_verified'):
        rows = [r for r in rows if r.get('date') != today]
        rows.append({'date': today,
                     'coverage_ratio_market': rolling_summary.get('coverage_ratio_market'),
                     'coverage_ratio_listed_years': rolling_summary.get('coverage_ratio_listed_years'),
                     'markets': {m: {k: v.get(k) for k in ('universe_symbols', 'known_items',
                                                            'expected_items_audited', 'coverage_ratio_audited',
                                                            'coverage_ratio_listed_years')}
                                 for m, v in rolling_summary.get('markets', {}).items()}})
    rows.sort(key=lambda r: r['date'])
    return {'scope': 'SIX_FACTOR_PROVISIONAL_DAILY', 'verified': False, 'days': rows[-keep:],
            'note': '每日全母體一次的固定分母診斷；資料仍為初步核對，不能用於95%切換。'}


def seconds_budget(value, default=140.0):
    """Audit time budget; the remaining step time is kept for the final write."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return default
    return seconds if math.isfinite(seconds) and seconds > 0 else default


def bounded_read(keys, deadline):
    """Read within the remaining budget.

    Raises BudgetSpent when the budget is gone or PostgreSQL cancelled the read
    at its timeout. Any other failure (SQL, connection, bad JSON) propagates:
    the step then fails visibly and the previous snapshot is left untouched."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BudgetSpent('time_budget')
    try:
        return get_many(keys, timeout_seconds=min(READ_SECONDS, remaining))
    except Exception as exc:
        if is_query_timeout(exc):
            raise BudgetSpent('query_timeout') from exc
        raise


def listing_years():
    """{symbol: first listing year} from the official registries (diagnostic only)."""
    out={}
    try:
        docs=get_many(['official:catalog:TW','official:catalog:TWO'])
    except Exception:
        return out
    for market in ('TW','TWO'):
        data=(docs.get('official:catalog:'+market) or {}).get('data') or {}
        if not isinstance(data,dict):continue
        for code,row in data.items():
            listed=row.get('listed') if isinstance(row,dict) else None
            if isinstance(listed,str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}',listed):
                out[f'{code}.{market}']=int(listed[:4])
    return out


def pre_listing(six, listed_year, current_year, ends=None):
    """Required items for years before the stock was first listed on its
    current exchange, and how many of them are missing. None when the listing
    year is unknown. Coverage itself is unchanged."""
    if type(listed_year) is not int:
        return None
    from jobs.v26_six_factor_coverage import HISTORY_YEARS, DIVIDEND_YEARS
    years={'eps':HISTORY_YEARS,'roe_pct':HISTORY_YEARS,'fcf':HISTORY_YEARS,'cash_yield_pct':HISTORY_YEARS,
           'cash_dividend_years':DIVIDEND_YEARS}
    from jobs.v26_six_factor_coverage import field_ends
    ends=ends or field_ends(None, current_year)
    expected=missing=0
    for field,span in years.items():
        early=[y for y in range(ends[field]-span+1,ends[field]+1) if y<listed_year]
        expected+=len(early)
        missing+=len(set(early)&set(six['missing_years'].get(field,[])))
    if ends['revenue_cagr']<listed_year:   # revenue CAGR for the last fiscal year
        expected+=1
        missing+=int(bool(six['missing_years'].get('revenue_cagr')))
    return {'expected':expected,'missing':missing}


def run():
    started = time.monotonic()
    init_db()
    # A run killed by the step timeout writes nothing, so the whole pass is
    # lost. Stop auditing at the budget and persist what was read instead;
    # the cursor resumes from there and the pass is not counted as full.
    # Each read is bounded by the remaining budget, so the step's last ~40 s
    # stay free for the cash-sample check and the single final write.
    deadline = started + seconds_budget(os.getenv('COVERAGE_SECONDS'))
    now = time.time()
    today=local_now().date();year_now=today.year
    from jobs.v26_six_factor_coverage import field_ends
    # Windows end at the latest fiscal year that is due (until the deadlines in
    # app.services.fiscal_year the previous year is still being published and is not a gap).
    ends=field_ends(today)
    years = list(range(ends['eps'], ends['eps'] - 5, -1))
    markets = [get('universe:small:' + market, {}) for market in ('TW', 'TWO')]
    complete = all(m.get('complete') is True and m.get('rows') for m in markets)
    symbols = sorted({row.get('symbol') for m in markets for row in m.get('rows', [])
                      if isinstance(row, dict) and re.fullmatch(r'\d{4}\.(TW|TWO)', str(row.get('symbol', '')))})
    trusted = verified_market_symbols(get,now,get_many)
    if trusted:
        symbols=trusted
        complete=True
    if not symbols:
        return {'state': 'no_universe', 'verified': False}
    listing=listing_years()
    observations={}
    total_known = 0
    six_known = 0
    six_expected = 0
    six_missing = {}
    priority = []
    completed_symbols = []
    previous = get('v26:priority:partial', {})
    rolling_previous=get('v27:coverage:rolling_observations',{})
    previous_waiting = previous.get('waiting_since', {}) if isinstance(previous, dict) else {}
    if not isinstance(previous_waiting, dict):
        previous_waiting = {}
    # Bound each invocation and rotate through the market across schedules.
    # Partial snapshots must never be presented as whole-market coverage.
    # COVERAGE_BATCH_LIMIT=all audits the whole verified universe in one pass,
    # giving a fixed-denominator TW/TWO ratio instead of a rotating sample.
    batch_limit = batch_size(os.getenv('COVERAGE_BATCH_LIMIT', '80'), len(symbols))
    cursor = int(get('v26:coverage:cursor', {'value': 0}).get('value', 0)) % len(symbols)
    selected = (symbols[cursor:] + symbols[:cursor])[:batch_limit]
    audited = 0
    stopped_early = False
    stop_reason = None
    for offset in range(0, len(selected), SYMBOLS_PER_READ):
        batch = selected[offset:offset + SYMBOLS_PER_READ]
        try:
            docs = bounded_read([f'{prefix}{symbol}' for symbol in batch for prefix in PREFIX_KEYS], deadline)
        except BudgetSpent as spent:
            stopped_early, stop_reason = True, str(spent)
            break
        audited += len(batch)
        for symbol in batch:
            quote = docs.get('quote:' + symbol, {})
            if quote.get('kind') == 'ETF':
                continue
            six = from_documents(symbol, docs, today=today)
            six_known += six['complete_items']
            six_expected += six['expected_items']
            observations[symbol]={'six_known':six['complete_items'],'six_expected':six['expected_items'],
                'missing_by_factor':{f:len(gaps) for f,gaps in six['missing_years'].items()},
                'unproven_by_factor':{f:len(gaps) for f,gaps in six['unproven_years'].items()},
                # Which years are missing (non-empty factors only), for the
                # per-year diagnostic; same gaps as missing_by_factor.
                'missing_years':{f:sorted(gaps) for f,gaps in six['missing_years'].items() if gaps}}
            pre=pre_listing(six, listing.get(symbol), year_now, ends)
            if pre is not None:
                observations[symbol]['pre_listing']=pre
            for field, gaps in six['missing_years'].items():
                six_missing[field] = six_missing.get(field, 0) + len(gaps)
            status = inspect(symbol, docs, years)
            total_known += status['known']
            # A partial EPS/ROE history is useful for prioritization, but is
            # not proof that a stock meets the user's multi-factor criteria.
            if not status['missing']:
                completed_symbols.append(symbol)
            else:
                priority.append({'symbol': symbol,
                                 'missing_fields': len(status['missing']),
                                 'requested_at': previous_waiting.get(symbol, now)})
    # A rotating 80-stock sample can legitimately miss all newly updated stocks.
    # Verify the last cash-dividend worker's concrete writes separately, without
    # counting them twice or claiming the sample covers the entire market.
    # Everything after the audit shares one absolute publish window that starts
    # now: it neither borrows unused audit time nor extends past an overrun.
    publish_deadline = time.monotonic() + PUBLISH_SECONDS
    sample_deadline = min(publish_deadline - WRITE_SECONDS, time.monotonic() + 10)
    try:
        last_cash = bounded_read(['jobs:cash_dividends'], sample_deadline).get('jobs:cash_dividends', {})
    except BudgetSpent:
        last_cash = {}
    cash_samples = last_cash.get('updated_samples', [])
    cash_checked = 0
    cash_verified = 0
    cash_missing = []
    if isinstance(cash_samples, list):
        samples = [item for item in cash_samples[:20]
                   if isinstance(item, dict)
                   and re.fullmatch(r'\d{4}\.(TW|TWO)', str(item.get('symbol', '')))
                   and str(item.get('year', '')).isdigit()]
        sample_keys = list(dict.fromkeys('cashflow:official:' + item['symbol'] for item in samples))
        sample_docs = {}
        # Optional cross-check: bounded, and skipped (not counted) if it cannot finish.
        for i in range(0, len(sample_keys), 80):
            try:
                sample_docs.update(bounded_read(sample_keys[i:i + 80], sample_deadline))
            except BudgetSpent:
                samples = []
                break
        for item in samples:
            cash_checked += 1
            row = sample_docs.get('cashflow:official:' + item['symbol'], {}).get('rows', {}).get(str(item['year']), {})
            if number(row.get('cash_dividends_paid')):
                cash_verified += 1
            else:
                cash_missing.append(item['symbol'] + ':' + str(item['year']))
    rolling=accumulate(rolling_previous,symbols,observations,year_now,now,bool(trusted),window=ends)
    retained_priority=prioritize_missing([
        {'symbol':symbol,'missing_fields':row['six_expected']-row['six_known'],
         'requested_at':row['waiting_since']}
        for symbol,row in rolling['entries'].items() if row['six_known']<row['six_expected']
    ],now=now)[:160]
    priority = prioritize_missing(priority, now=now)
    count = len(priority) + len(completed_symbols)
    summary = {'state': 'diagnostic', 'at': now, 'market_complete': complete,
               'market_symbols': count, 'universe_symbols': len(symbols), 'batch_complete': audited == len(symbols), 'audited_symbols': audited, 'stopped_early': stopped_early, 'stop_reason': stop_reason, 'years': years, 'fields': list(FIELDS),
               'known_fields': total_known, 'expected_fields': count * 15,
               'last_cash_write_checked': cash_checked,
               'last_cash_write_verified': cash_verified,
               'last_cash_write_missing': cash_missing,
               'partial_coverage_ratio': round(total_known / (count * 15), 4) if count else None,
               'verified': False,
               'note': '僅EPS/ROE/現金股利支出三欄診斷；不含FCF、營收CAGR、殖利率與十年配息，不能觸發95%切換'}
    six_summary={
        'at': now, 'scope': 'SIX_FACTOR_PROVISIONAL', 'verified': False,
        'market_complete': bool(trusted) and count == len(symbols), 'stock_count': count,
        'universe_symbols': len(symbols), 'audited_symbols': audited, 'stopped_early': stopped_early,
        'stop_reason': stop_reason,
        'known_items': six_known, 'expected_items': six_expected,
        'coverage_ratio': round(six_known / six_expected, 4) if six_expected else None,
        'missing_by_factor': six_missing,
        'note': '六項指標既有資料初步診斷；未完成官方來源交叉核對，不能用於95%切換。',
    }
    six_priority_snapshot={
        'at': now, 'scope': 'SIX_FACTOR_PROVISIONAL',
        'symbols': [row['symbol'] for row in retained_priority],
        'waiting_since': {row['symbol']: row['requested_at'] for row in retained_priority},
        'verified': False,
    }
    # Keep a bounded snapshot. The worker rotates through this list and its
    # own checkpoint; this is not yet the full six-factor priority engine.
    three_priority={'at': now,
                                  'symbols': [row['symbol'] for row in priority] + sorted(completed_symbols),
                                  'waiting_since': {row['symbol']: row['requested_at'] for row in priority},
                                  'scope': 'THREE_FIELD_DIAGNOSTIC'}
    try:
        history = bounded_read(['v27:coverage:daily_history'],
                               publish_deadline - WRITE_SECONDS).get('v27:coverage:daily_history', {})
    except BudgetSpent:
        # Without the stored series, do not risk replacing it; keep the old one.
        history = None
    documents = {'v26:coverage:cursor':{'value':(cursor+audited)%len(symbols)},
              'v26:coverage:diagnostic':summary,
              'v27:coverage:six_factor_provisional':six_summary,
              'v27:priority:six_factor_provisional':six_priority_snapshot,
              'v26:priority:partial':three_priority,
              'v27:coverage:rolling_observations':rolling,
              'v27:coverage:rolling':rolling['summary'],
              }
    if history is not None:
        documents['v27:coverage:daily_history'] = daily_history(history, rolling['summary'], str(local_now().date()),
                                                               full_pass=audited == len(symbols))
    # The write is bounded too (statement and lock timeout); if it is cancelled
    # the step fails and the previous snapshot stays as it was.
    remaining = publish_deadline - time.monotonic()
    if remaining <= 0:
        # Fail before writing: the step reports it and the old snapshot stays.
        raise BudgetSpent('publish_budget')
    put_many(documents, timeout_seconds=min(WRITE_SECONDS, remaining))
    return {**summary,'rolling':rolling['summary']}


if __name__ == '__main__':
    print(run())
