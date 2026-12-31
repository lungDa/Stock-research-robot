"""Resumable five-year adjusted history using free prices and verified corporate actions."""
import argparse
from datetime import date, timedelta
import json
import os
import re
import time

from app.db import budget_used, get, get_many, init_db, leased, put, put_many
from app.providers.annual_free import FINMIND, finite, valid_day
from app.providers.bounded_http import ResourceLimitError, fetch_json
from app.providers.corporate_actions import CATALOG_FEEDS, FEEDS, EventMismatch, adjust, compact, request_parameters
from app.providers.date_windows import covers, replace_window
from app.providers.finmind_batch import SourceRejected
from app.providers.source_errors import describe
from app.services.data_queue import source_slot
from app.services.freshness import local_now
from app.services.market_recommendations import calendar
from app.services.trading_calendar import expected_close, session, valid_calendar

DATASET = 'TaiwanStockPrice'
SOURCE = 'FinMind / TaiwanStockPrice + verified corporate action references'
STAGING = 'defensive:free_history:'
CATALOG_CONTRACT = 'whole_catalog_v1'
CATALOG_PREFIX = 'defensive:action_catalog:'
PREFIX = 'defensive:adjusted:'
SYMBOL_SECONDS = 60   # Time per symbol in one call (lease is 180 s for at most two symbols).


class InvalidPriceRow(ValueError):
    """'invalid adjusted price', carrying the shape of the rejected row for the run result."""

    def __init__(self, shape):
        super().__init__('invalid adjusted price')
        self.shape = shape


def price_rows(payload, symbol, start, end, read):
    if not isinstance(payload, dict) or payload.get('status') != 200:
        raise SourceRejected(payload.get('status') if isinstance(payload, dict) else None)
    if not isinstance(payload.get('data'), list):
        raise ValueError('invalid adjusted history')
    code = symbol.split('.')[0]
    rows = {}
    for raw in payload['data']:
        if not isinstance(raw, dict) or str(raw.get('stock_id')) != code:
            raise ValueError('adjusted history company mismatch')
        day = valid_day(raw.get('date'))
        if day is None or not start <= day <= end or session(day, read) is not True:
            raise ValueError('adjusted history date is outside verified sessions')
        opening, close = (finite(raw.get(field)) for field in ('open', 'close'))
        if opening is None or close is None or min(opening, close) <= 0:
            if no_trade_row(raw):
                continue   # A session with no trade (FinMind gives 0 prices): no row.
            raise InvalidPriceRow(row_shape(raw))
        row = {'date': str(day), 'open': opening, 'close': close}
        if day in rows and rows[day] != row:
            raise ValueError('conflicting adjusted history rows')
        rows[day] = row
    return rows


def no_trade_row(raw):
    """FinMind lists a session a thin stock did not trade (e.g. 1213 大飲) with prices 0.
    Idle = no trading evidence (volume and traded value each 0 or absent) and either every price
    (open, high, low, close) 0, or open and close 0 with volume reported as 0. Such a row is left
    out (the session counts as not observed; it never becomes a price). Anything else with a 0
    price is still a bad row, and its shape is reported."""
    prices = [finite(raw.get(field)) for field in ('open', 'max', 'min', 'close')]
    volume, money = (raw.get(field) for field in ('Trading_Volume', 'Trading_money'))
    # Positive volume or traded value is evidence of trading: never treated as idle.
    traded = any(value is not None and (finite(value) is None or finite(value) != 0) for value in (volume, money))
    if traded:
        return False
    if all(price == 0 for price in prices):
        return True
    return volume is not None and prices[0] == 0 and prices[3] == 0


def row_shape(raw):
    """Which fields of a rejected row are zero, missing or positive (no values: logs are public)."""
    def kind(value):
        number = finite(value)
        return 'missing' if number is None else 'zero' if number == 0 else 'positive' if number > 0 else 'negative'
    return {field: kind(raw.get(field)) for field in
            ('open', 'max', 'min', 'close', 'Trading_Volume', 'Trading_money', 'Trading_turnover')}


def parse(payload, symbol, start, end, read):
    rows = price_rows(payload, symbol, start, end, read)
    if end not in rows:
        raise ValueError('latest verified session is missing')
    coverage = {}
    for years in (1, 3, 5):
        boundary = anniversary(end, years)
        expected = observed = 0
        day = boundary + timedelta(days=1)
        while day <= end:
            active = session(day, read)
            if active is None:
                raise ValueError('verified historical trading calendar required')
            expected += active
            observed += day in rows
            day += timedelta(days=1)
        coverage[str(years)] = {'sessions': expected, 'observed': observed,
                                'ratio': observed / expected if expected else None}
    return {'symbol': symbol, 'source': SOURCE,
            'as_of': str(end), 'coverage': coverage,
            'rows': [rows[day] for day in sorted(rows)]}


def anniversary(day, years):
    try:
        return day.replace(year=day.year - years)
    except ValueError:
        return day.replace(year=day.year - years, day=28)


def next_window(state, start, end, limit_days=366):
    """Select the first uncovered interval, bounded by the last successful request size."""
    cursor = start
    for window in sorted(state.get('coverage_windows', []), key=lambda w: w['start']):
        a, b = date.fromisoformat(window['start']), date.fromisoformat(window['end'])
        if b < cursor:
            continue
        if a > cursor:
            end = min(end, a - timedelta(days=1))
            break
        cursor = max(cursor, b + timedelta(days=1))
        if cursor > end:
            return None
    if cursor > end:
        return None
    limit = max(1, min(int(state.get('window_days', limit_days)), limit_days))
    return {'start': str(cursor), 'end': str(min(end, cursor + timedelta(days=limit-1)))}


def merge_coverage(windows, start):
    """Compact adjoining verified intervals; keep at most the retained history."""
    merged = []
    for window in sorted(windows, key=lambda value: value['start']):
        a = max(date.fromisoformat(window['start']), start)
        b = date.fromisoformat(window['end'])
        if a > b:
            continue
        if merged and a <= date.fromisoformat(merged[-1]['end']) + timedelta(days=1):
            merged[-1]['end'] = max(merged[-1]['end'], str(b))
        else:
            merged.append({'start':str(a), 'end':str(b)})
    return merged


def assemble(symbol, start, end, states, read):
    """Publish only when price and all four event intervals have been verified."""
    if not all(covers(states[feed].get('coverage_windows', []), start, end)
               for feed in (DATASET, *FEEDS)):
        return None
    raw = [row for row in states[DATASET]['records'] if str(start) <= row['date'] <= str(end)]
    feeds = {feed: {**states[feed], 'status':'ok', 'events': states[feed]['records']} for feed in FEEDS}
    adjusted, events = adjust(raw, feeds, symbol)
    days = [date.fromisoformat(row['date']) for row in adjusted]
    for event in events:
        day = date.fromisoformat(event['date'])
        previous = day - timedelta(days=1)
        while previous >= start and session(previous, read) is False:
            previous -= timedelta(days=1)
        if previous not in days or day not in days or days.index(day) - days.index(previous) != 1:
            raise ValueError('corporate action previous trading session is missing')
    data = []
    for row in adjusted:
        factor = row['adjustment_factor']
        data.append({'date':row['date'], 'stock_id':symbol.split('.')[0],
                     'open':row['open'] * factor, 'close':row['adjusted_close']})
    if any(abs(b['close']/a['close'] - 1) > .30 for a,b in zip(data, data[1:])):
        raise ValueError('unexplained adjusted price jump')
    history = parse({'status':200,'data':data}, symbol, start, end, read)
    history['raw_rows'] = sorted(raw, key=lambda row: row['date'])
    history['adjustment_events'] = events
    history['price_basis'] = 'latest_price_adjusted'
    history['catalog_contract'] = CATALOG_CONTRACT
    return history


# 2026-12-30: 24 a day left the retry queue at 20 for days (about 6 requests a symbol). 36 for a
# 3-7 day trial; the shared FinMind cap below is unchanged, so other jobs lose at most 12 a day.
# 2026-12-31: the token's real limit is 600 an hour (measured); caps live in finmind_budget.
from app.services.finmind_budget import DAILY as FINMIND_DAILY, DEFENSIVE as DEFENSIVE_DAILY  # noqa: E402


def finmind_used_up():
    from app.services.data_queue import background_cap
    from app.services.freshness import local_now
    try:
        return budget_used('finmind:' + str(local_now().date())) >= background_cap('finmind', FINMIND_DAILY)
    except Exception:
        return False   # Unreadable: let the atomic reservation decide.


def run(symbols):
    symbols = list(dict.fromkeys(symbols))
    if not 1 <= len(symbols) <= 2 or any(
        not re.fullmatch(r'\d{4,6}[A-Z]?\.(TW|TWO)', symbol) for symbol in symbols
    ):
        raise ValueError('supply one or two Taiwan symbols with exchange suffix')
    token = os.getenv('FINMIND_TOKEN', '').strip()
    if not token:
        return {'state': 'not_configured'}
    init_db()
    with leased('annual:worker', 180) as acquired:
        if not acquired:
            return {'state': 'busy'}
        now = local_now()
        stamp = time.time()
        calendar_cache = {}

        def read(key, default=None):
            if key not in calendar_cache:
                calendar_cache[key] = get(key, default)
            return calendar_cache[key]

        end = expected_close(now, read)
        if end is None:
            missing_year = next((year for year in (now.year, now.year - 1)
                                 if not valid_calendar(read(f'recommendations:calendar:{year}', {}), year)), None)
            if missing_year is None:
                return {'state': 'calendar_missing'}
            return fill_calendar(missing_year)
        start = anniversary(end, 5)
        for year in range(start.year, end.year + 1):
            if not valid_calendar(read(f'recommendations:calendar:{year}', {}), year):
                return fill_calendar(year)
        results = {}
        call_started = time.monotonic()
        for symbol in symbols:
            key = PREFIX + symbol
            previous = get(key, {})
            if previous.get('as_of') == str(end) and previous.get('source') == SOURCE and previous.get('catalog_contract') == CATALOG_CONTRACT:
                results[symbol] = {'state': 'cached', 'coverage': previous['coverage']}
                continue
            keys = {feed: STAGING + symbol + ':' + feed for feed in (DATASET, *FEEDS)}
            saved = get_many(keys.values())
            states = {feed: saved.get(doc_key, {}) for feed, doc_key in keys.items()}
            for catalog_feed in CATALOG_FEEDS:
                if states[catalog_feed].get('catalog_contract') != CATALOG_CONTRACT:
                    states[catalog_feed] = {}
            # Each new session extends all five sources by a day. One window per call could
            # never keep up with that (1210.TW cycled 1->3->1 of 5 feeds for days), so a call keeps
            # going until the symbol is complete, a source fails, or the call's time is used.
            outcome, stop_all, feed = None, False, None
            requests_made = 0   # Reported with a budget stop: work done before the cap was hit.
            for _ in range(2 * len(states)):
                if time.monotonic() - call_started > SYMBOL_SECONDS * (len(results) + 1):
                    break
                missing = [(feed, next_window(state, start, end, 366 if feed == DATASET else 1830))
                           for feed, state in states.items()]
                missing = [(feed, window) for feed, window in missing if window is not None]
                if not missing:
                    break
                available = [(feed, window) for feed, window in missing
                             if stamp >= states[feed].get('next_attempt', 0)]
                if not available:
                    outcome = {'state':'cooldown'} if feed is None else None
                    break
                feed, window = available[0]
                state = states[feed]
                catalog = get(CATALOG_PREFIX + feed, {}) if feed in CATALOG_FEEDS else {}
                cached_catalog = (catalog.get('catalog_contract') == CATALOG_CONTRACT and
                    covers(catalog.get('coverage_windows', []), window['start'], window['end']))
                try:
                    if cached_catalog:
                        payload = {'status':200,'data':catalog['records']}
                    elif feed in CATALOG_FEEDS and stamp < get(CATALOG_PREFIX + feed + ':retry', {}).get('next_attempt', 0):
                        outcome = {'state':'cooldown','feed':feed}   # Shared: one oversized catalog, not one per symbol.
                        break
                    else:
                        if stamp < get('annual:source:finmind', {}).get('next_attempt', 0):
                            outcome = {'state':'cooldown'}
                            break
                        # Say which cap stopped the call, and do not spend a defensive slot when the
                        # shared FinMind day is already used up (the second reservation would fail).
                        if finmind_used_up():
                            outcome, stop_all = {'state':'budget','budget':'finmind'}, True
                            break
                        if not source_slot('defensive_history', DEFENSIVE_DAILY):
                            outcome, stop_all = {'state':'budget','budget':'defensive_history'}, True
                            break
                        if not source_slot('finmind', FINMIND_DAILY):
                            outcome, stop_all = {'state':'budget','budget':'finmind'}, True
                            break
                        # A whole-market catalog is always fetched for the full retained span, never
                        # for one symbol's catch-up window: a one-day window is usually empty (no
                        # market-wide event that day), and the stored copy must cover every symbol's
                        # window for the day, not only this one's.
                        fetch_start = str(start) if feed in CATALOG_FEEDS else window['start']
                        requests_made += 1
                        payload = fetch_json(FINMIND, request_parameters(feed, symbol, fetch_start, window['end']),
                                             headers={'Authorization':'Bearer ' + token},
                                             max_bytes=786432, seconds=10, socket_timeout=(3,4))
                    if not isinstance(payload, dict) or payload.get('status') != 200:
                        raise SourceRejected(payload.get('status') if isinstance(payload, dict) else None)
                    if feed == DATASET:
                        price = price_rows(payload, symbol, date.fromisoformat(window['start']),
                                           date.fromisoformat(window['end']), read)
                        if window['end'] == str(end) and end not in price:
                            raise ValueError('latest verified session is missing')
                        records = list(price.values())
                    else:
                        raw_events = payload.get('data')
                        if feed in CATALOG_FEEDS:
                            if not isinstance(raw_events, list) or not raw_events:
                                raise ValueError('whole company action catalog is empty or invalid')
                            if not cached_catalog:
                                put(CATALOG_PREFIX + feed, {'records':raw_events,
                                    'coverage_windows':[{'start':str(start),'end':str(end)}],
                                    'catalog_contract':CATALOG_CONTRACT})
                            state = {**state,'catalog_contract':CATALOG_CONTRACT}
                        records = compact(feed, raw_events, symbol, window['start'], window['end'])
                    state = {**state, 'records':[row for row in replace_window(state.get('records', []), records, window)
                                        if row['date'] >= str(start)],
                             'coverage_windows':merge_coverage(state.get('coverage_windows', []) + [window], start),
                             'next_attempt':0, 'contract_failures':0}
                    states[feed] = state
                    put(keys[feed], state)
                except ResourceLimitError as exc:
                    if feed in CATALOG_FEEDS:
                        put(CATALOG_PREFIX + feed + ':retry', {'next_attempt':stamp+3600})
                        put(keys[feed], {**state,'catalog_contract':CATALOG_CONTRACT,'next_attempt':stamp+3600})
                        outcome = {'state':'failed','feed':feed,'reason':'catalog_exceeded_budget'}
                        break
                    days = (date.fromisoformat(window['end']) - date.fromisoformat(window['start'])).days + 1
                    put(keys[feed], {**state,'window_days':max(1, days//2),'next_attempt':stamp+60 if days>1 else stamp+3600})
                    outcome = {'state':'backfilling','feed':feed,'reason':'window_split' if days>1 else 'window_limit'}
                    break
                except Exception as exc:
                    detail = describe(exc, '台股原始行情／公司行動')
                    # A response that fails the same check again will keep failing: back off
                    # 1 h, 6 h, 24 h, then 72 h so one symbol does not spend the daily FinMind
                    # slots every run. Network/HTTP errors keep the hourly retry.
                    # The count survives network errors in between and resets only on success.
                    contract = detail['error_code'] == 'contract'
                    repeats = int(state.get('contract_failures', 0) or 0) + (1 if contract else 0)
                    wait = (3600, 6 * 3600, 24 * 3600, 72 * 3600)[min(repeats, 4) - 1] if contract else 3600
                    put(keys[feed], {**state,'next_attempt':stamp+wait,'last_failure':detail,
                                     'contract_failures':repeats,
                                     **({'catalog_contract':CATALOG_CONTRACT} if feed in CATALOG_FEEDS else {})})
                    if detail['error_code'] in ('http_401', 'http_402', 'http_403', 'http_429'):
                        # 402 = FinMind's "Requests reach the upper limit": a shared cool-down.
                        put('annual:source:finmind', {'next_attempt':stamp+86400})
                    outcome = {'state':'failed','feed':feed,**detail,
                                       **({'repeats':repeats} if contract else {}),
                                       **({'row_shape':exc.shape} if isinstance(exc, InvalidPriceRow) else {})}
                    break
            if outcome is not None:
                if outcome.get('state') == 'budget' and requests_made:
                    outcome = {**outcome, 'requests': requests_made}
                results[symbol] = outcome
                if stop_all:
                    break
                continue
            try:
                history = assemble(symbol, start, end, states, read)
            except (ValueError, TypeError, KeyError, OverflowError) as exc:
                results[symbol] = {'state':'failed', **describe(exc, '台股還原驗證'),
                                   **(exc.detail if isinstance(exc, EventMismatch) else {})}
                continue
            if history is None:
                results[symbol] = {'state':'backfilling','feed':feed,
                                   'completed_feeds':sum(covers(s.get('coverage_windows', []), start, end)
                                                         for s in states.values()),
                                   'total_feeds':len(states)}
                continue
            put(key, history)
            moved = sum(1 for event in history.get('adjustment_events') or () if event.get('moved_from'))
            results[symbol] = {'state':'updated','coverage':history['coverage'],
                               **({'closure_moved_events': moved} if moved else {})}
        return {'state':'finished' if len(results)==len(symbols) and all(
                    row['state'] in ('cached','updated') for row in results.values()) else 'partial',
                'as_of':str(end),'symbols':results}


def fill_calendar(year):
    try:
        calendar(year)
    except Exception as exc:
        return {'state': 'calendar_failed', 'year': year, **describe(exc, '歷史交易日曆')}
    return {'state': 'calendar_updated', 'year': year}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('symbols', nargs='+')
    args = parser.parse_args()
    result = run(args.symbols)
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result['state'] in ('finished', 'calendar_updated') else 1)
