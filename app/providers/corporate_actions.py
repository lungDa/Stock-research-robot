"""Latest-price-anchored Taiwan adjustments using verified free event references.
Readers use persisted data only. Raw closes and volumes are never overwritten.
"""
import math
import re
from datetime import date
from app.providers.date_windows import covers

FEEDS = {
    'TaiwanStockDividendResult': ('before_price', 'after_price'),
    'TaiwanStockSplitPrice': ('before_price', 'after_price'),
    'TaiwanStockParValueChange': ('before_close', 'after_ref_close'),
    'TaiwanStockCapitalReductionReferencePrice': ('ClosingPriceonTheLastTradingDay', 'PostReductionReferencePrice'),
}
BASIS = 'latest_price_adjusted'
CATALOG_FEEDS = ('TaiwanStockSplitPrice', 'TaiwanStockParValueChange')
# Per-company feeds; the two catalog feeds are fetched once per day for the
# whole market and shared by every symbol (corporate:catalog:<feed>).
SYMBOL_FEEDS = tuple(f for f in FEEDS if f not in CATALOG_FEEDS)
CATALOG_CONTRACT = 'shared_catalog_v2'
# Per-company documents written with the post-close certification rule. Older
# documents could certify "today" from a morning download and are not trusted.
FEED_CONTRACT = 'certified_after_close_v1'
COMPANY_ID = re.compile(r'\d{4,6}[A-Z]?')
# Whole-market catalogs are requested from this date so a valid response is
# never empty; an empty response is treated as a failed download.
CATALOG_SINCE = '2015-01-01'


def catalog_key(feed):
    return 'corporate:catalog:' + feed


def state_keys(symbol):
    """Database keys that one symbol's adjustment check reads."""
    return ['corporate:feed:'+symbol+':'+f for f in SYMBOL_FEEDS] + [catalog_key(f) for f in CATALOG_FEEDS]


def feed_state(read, symbol, feed):
    """Return one symbol's view of a feed; catalog feeds come from the shared copy."""
    if feed not in CATALOG_FEEDS:
        state = read('corporate:feed:'+symbol+':'+feed, {}) or {}
        return state if state.get('feed_contract') == FEED_CONTRACT else {}
    catalog = read(catalog_key(feed), {}) or {}
    if (catalog.get('status') != 'ok' or catalog.get('catalog_contract') != CATALOG_CONTRACT
            or not isinstance(catalog.get('events'), dict) or not isinstance(catalog.get('invalid'), list)):
        return {}
    code = symbol.split('.')[0]
    if code in catalog.get('invalid', []):
        # This company's catalog rows failed validation; never treat as "no events".
        return {'status': 'invalid'}
    return {'status': 'ok', 'coverage_windows': catalog.get('coverage_windows', []),
            'events': (catalog.get('events') or {}).get(code, [])}


def request_parameters(feed, symbol, start, end):
    # FinMind documents these two as whole-catalog endpoints.
    if feed == 'TaiwanStockSplitPrice':
        return {'dataset': feed}
    if feed == 'TaiwanStockParValueChange':
        return {'dataset': feed, 'start_date': start}
    return {'dataset': feed, 'data_id': symbol.split('.')[0], 'start_date': start, 'end_date': end}


def positive(value):
    if isinstance(value, bool):raise ValueError('invalid reference price')
    value = float(value)
    if not math.isfinite(value) or value <= 0:raise ValueError('invalid reference price')
    return value


def compact(feed, records, symbol, start, end):
    if not isinstance(records, list):raise ValueError('invalid event response')
    before, after = FEEDS[feed]
    events = {}
    for row in records:
        if not isinstance(row, dict):raise ValueError('invalid event row')
        if str(row.get('stock_id')) != symbol.split('.')[0]:
            # Split and par-value endpoints document a whole-catalog response.
            if feed in ('TaiwanStockSplitPrice','TaiwanStockParValueChange'):continue
            raise ValueError('event company mismatch')
        day = date.fromisoformat(row['date']).isoformat()
        if not start <= day <= end:continue
        event = {'date':day,'before':positive(row[before]),'after':positive(row[after]),'feed':feed}
        if day in events and events[day] != event:raise ValueError('conflicting event references')
        events[day] = event
    return list(events.values())


def compact_catalog(feed, records, start, end):
    """Whole-market catalog: events grouped by company code.

    A malformed row only invalidates its own company, which then stays
    unverified; the response as a whole must still be a list of rows."""
    if feed not in CATALOG_FEEDS:raise ValueError('not a catalog feed')
    if not isinstance(records, list) or not records:raise ValueError('whole-market event catalog is empty or invalid')
    before, after = FEEDS[feed]
    events, invalid = {}, set()
    valid_rows = 0
    for row in records:
        if not isinstance(row, dict) or not str(row.get('stock_id') or '').strip():
            raise ValueError('invalid event row')
        code = str(row['stock_id']).strip()
        if not COMPANY_ID.fullmatch(code):
            # An unrecognised id cannot be matched to a symbol; never certify it.
            raise ValueError('unrecognised company id in catalog')
        # Validate every row, in or out of the window, so a changed schema can
        # never pass as "no events in this period".
        try:
            day = date.fromisoformat(row['date']).isoformat()
            event = {'date':day,'before':positive(row[before]),'after':positive(row[after]),'feed':feed}
        except (KeyError, TypeError, ValueError):
            invalid.add(code);continue
        valid_rows += 1
        if not start <= day <= end:continue
        company = events.setdefault(code, {})
        if day in company and company[day] != event:
            invalid.add(code);continue
        company[day] = event
    if not valid_rows:raise ValueError('whole-market event catalog has no valid rows')
    return ({code:list(days.values()) for code,days in events.items() if code not in invalid}, sorted(invalid))


class EventMismatch(ValueError):
    """An event that cannot be matched to the daily rows. str() stays the old message (the
    public reason mapping keys on it); the attributes say which check failed, without prices."""
    def __init__(self, check, feed, event_date, previous_date=None, gap_bps=None):
        super().__init__('事件日期／前收盤價無法與日線核對')
        self.detail = {'check': check, 'feed': feed, 'event_date': event_date,
                       **({'previous_row_date': previous_date} if previous_date else {}),
                       **({'gap_bps': gap_bps} if gap_bps is not None else {})}


def _closure_moves(events, dates):
    """An event dated on a verified unscheduled closure (typhoon) takes effect on the next
    session. Only that case moves: the original day has no row, it is in UNSCHEDULED_CLOSURES,
    every day up to the next row is such a closure or a weekend, and the row is at most 7 days
    later. The factor applies to the same rows either way (those before the event); the
    previous-close check below still runs. Anything else stays where it is and fails closed."""
    from datetime import timedelta
    from app.services.trading_calendar import UNSCHEDULED_CLOSURES
    out = {}
    for day, event in sorted(events.items()):
        if day not in dates and day in UNSCHEDULED_CLOSURES:
            target = None
            current = date.fromisoformat(day)
            for _ in range(7):
                current += timedelta(days=1)
                closed = current.isoformat() in UNSCHEDULED_CLOSURES or current.weekday() >= 5
                if current.isoformat() in dates and not closed:
                    target = current.isoformat()
                if current.isoformat() in dates or not closed:
                    break   # first open weekday; a row on a closed day is suspect, so no move
            if target is not None:
                if target in events or target in out:
                    raise ValueError('同日公司行動來源衝突，未重複套用係數')
                event = {**event, 'date': target, 'moved_from': day}
                day = target
        out[day] = event
    return out


def adjust(rows, feeds, symbol):
    """Reject incomplete coverage, conflicts and unmatched pre-event closes."""
    rows = sorted(rows, key=lambda r:r['date'])
    if not rows:raise ValueError('沒有可還原的日線')
    start, end = rows[0]['date'], rows[-1]['date']
    if len({r['date'] for r in rows}) != len(rows):raise ValueError('日線日期重複')
    for row in rows:
        date.fromisoformat(row['date']);positive(row['close'])
    events = {}
    for feed in FEEDS:
        state = feeds.get(feed, {})
        if state.get('status') != 'ok' or not covers(state.get('coverage_windows',[]),start,end):
            raise ValueError('公司行動資料尚未涵蓋整段日線')
        for event in state.get('events',[]):
            day = event['date']
            if not start < day <= end:continue
            before, after = positive(event['before']), positive(event['after'])
            factor = after / before
            if not math.isfinite(factor) or factor <= 0:raise ValueError('還原係數無效')
            if day in events:
                old = events[day]
                if not (math.isclose(old['before'],before,abs_tol=.02,rel_tol=1e-6)
                        and math.isclose(old['after'],after,abs_tol=.02,rel_tol=1e-6)):
                    raise ValueError('同日公司行動來源衝突，未重複套用係數')
                continue
            events[day] = {**event,'before':before,'after':after,'factor':factor}
    events = _closure_moves(events, {r['date'] for r in rows})
    for day, event in events.items():
        index = next((i for i,r in enumerate(rows) if r['date'] == day),None)
        if not index:   # 0 cannot happen (events are after the first row); kept fail-closed.
            raise EventMismatch('event_day_missing', event.get('feed'), day)
        previous = float(rows[index-1]['close'])
        if not math.isclose(previous,event['before'],abs_tol=.02,rel_tol=1e-6):
            # Relative gap only (basis points, rounded): public logs never carry prices.
            gap = round((previous / event['before'] - 1) * 10000)
            raise EventMismatch('previous_close_mismatch', event.get('feed'), day, rows[index-1]['date'], gap)
    result = []
    for row in rows:
        factor = math.prod(e['factor'] for day,e in events.items() if row['date'] < day <= end)
        value = positive(row['close']) * factor
        if not math.isfinite(value) or value <= 0:raise ValueError('還原股價無效')
        result.append({**row,'adjusted_close':value,'adjustment_factor':factor})
    return result, list(events.values())


def attach(data, read=None):
    if not data.get('symbol','').endswith(('.TW','.TWO')):return data
    if read is None:
        from app.db import get
        read = get
    result = {**data,'technical_basis':BASIS,'adjustment_status':'missing',
              'ma20':None,'ma60':None,'adjusted_close':None,'volatility':None,
              'adjusted_history':[]}
    try:
        if data.get('technical_history_incomplete'):raise ValueError('歷史日線有缺口，等待月份回補')
        rows = data.get('history',[])
        if not rows or max(r['date'] for r in rows) != data.get('date'):raise ValueError('日線尚未涵蓋行情日')
        latest = max(rows,key=lambda r:r['date'])
        if positive(latest['close']) != positive(data.get('price')):raise ValueError('行情與日線收盤價不符')
        feeds = {f:feed_state(read, data['symbol'], f) for f in FEEDS}
        adjusted, events = adjust(rows, feeds, data['symbol'])
        values = [r['adjusted_close'] for r in adjusted]
        # Unexplained residual jumps still block technical signals.
        if any(abs(b/a-1) > .30 for a,b in zip(values,values[1:])):raise ValueError('還原後仍有未確認的大幅跳動')
        import pandas as pd
        result.update(adjustment_status='verified',adjustment_reason='公司行動期間與前收盤已核對',
                      adjustment_events=events,adjusted_history=adjusted,adjusted_close=values[-1],
                      adjustment_anchor=data['date'],
                      ma20=sum(values[-20:])/20 if len(values)>=20 else None,
                      ma60=sum(values[-60:])/60 if len(values)>=60 else None,
                      volatility=float(pd.Series(values).pct_change().std()*252**.5*100) if len(values)>=60 else None)
        if any(e['date'] > adjusted[max(0,len(adjusted)-20)]['date'] for e in events):result['volume_ratio']=None
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        result.update(adjustment_reason=str(exc),adjustment_events=[])
    warning = ('技術均線採最新價格基準還原；畫面股價與原始日線保留實際收盤價。' if result['adjustment_status']=='verified'
               else '還原資料未確認：'+result['adjustment_reason']+'；均線與波動暫不判定。')
    warnings=[w for w in data.get('warnings',[]) if not w.startswith(('還原資料未確認：','技術均線採最新價格基準還原'))]
    if result['adjustment_status']=='verified':
        warnings=[w for w in warnings if not w.startswith('歷史價格出現超過30%')]
    result['warnings'] = list(dict.fromkeys(warnings+[warning]))
    return result
