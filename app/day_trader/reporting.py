"""Opt-in four-mode research reports; no invented ranking scores."""
from app.db import get, put
from app.day_trader.ranking import rank_four_modes, LABELS, AWAITING_MINUTE_FEED, empty_reason

def preferences(user):
    return get("four_rankings:preferences:"+user, {"enabled":False})

def set_enabled(user, enabled):
    if type(enabled) is not bool:raise ValueError("enabled must be boolean")
    state={"enabled":enabled}
    put("four_rankings:preferences:"+user,state)
    return state

def latest(user):
    return get("four_rankings:latest:"+user,{})

def build_report(user, rows, as_of):
    """Call only with verified scores; intraday rows also need verified minute data."""
    result=rank_four_modes(rows)
    result["as_of"]=as_of
    put("four_rankings:latest:"+user,result)
    return result


# Fixed reason codes for the public job log; never the raw reason text.
ADJUSTMENT_CODES={
    '公司行動資料尚未涵蓋整段日線':'corporate_feed_not_covering',
    '日線尚未涵蓋行情日':'history_not_at_target',
    '歷史日線有缺口，等待月份回補':'history_gap',
    '行情與日線收盤價不符':'close_mismatch',
    '事件日期／前收盤價無法與日線核對':'event_unmatched',
    '同日公司行動來源衝突，未重複套用係數':'event_conflict',
    '還原後仍有未確認的大幅跳動':'residual_jump',
    '沒有可還原的日線':'no_history',
    '公司行動期間與前收盤已核對':'verified',
}


DAILY_PROBLEMS=('not_verified','no_ma60','short_history','not_at_target','gap','non_session_row','calendar_unknown')


def _component(checks):
    """Use only complete, explicitly evaluated conditions; no missing-as-zero."""
    if not checks or any(type(c.get('passed')) is not bool for c in checks):
        return None
    from math import isfinite
    weights=[c.get('weight') for c in checks]
    if any(type(w) not in (int,float) or not isfinite(w) or w<=0 for w in weights):
        return None
    return 100*sum(c['weight'] for c in checks if c['passed'])/sum(weights)


def official_closes(symbols, snapshots, target_date):
    """Target-day official closes from the market snapshots, by symbol."""
    from app.services.market_coverage import positive
    closes={}
    for symbol in symbols:
        code,market=symbol.rsplit('.',1)
        row=(snapshots or {}).get(market,{}).get(code)
        if isinstance(row,dict) and row.get('date')==target_date and positive(row.get('close')):
            closes[symbol]=row['close']
    return closes


def _target_day_quotes(quotes, symbols, user, target_date, snapshots, deadline, official=None, gaps=None):
    """Use target-day official rows for the watchlist (stocks only).

    The cached quote moves to the next session during trading hours, so the
    11:30 report (previous session) and the 19:30 report (before the evening
    refresh) would otherwise drop most of the watchlist as stale. A same-date
    cached quote whose price differs from the official snapshot close is
    rebuilt too. Quotes still missing daily technicals are rebuilt from the
    official monthly caches."""
    from app.services.market_recommendations import collect
    official=official_closes(symbols,snapshots,target_date) if official is None else official
    by_symbol={q['symbol']:q for q in quotes}
    def stale(s):
        cached=by_symbol.get(s) or {}
        return cached.get('date')!=target_date or (s in official and cached.get('price')!=official[s])
    wanted=[s for s in symbols if stale(s)]
    items=[]
    if wanted:
        items,_=collect(wanted,snapshots,target_date,user,deadline)
        for data,_rows in items:
            by_symbol[data['symbol']]=data
    kept=[by_symbol[s] for s in symbols if s in by_symbol and not stale(s)]
    return _checked_daily(kept,gaps),len(items)


_SESSIONS={}   # {date: (checked_at, is_session)}: one calendar read per day per hour.
# Unplanned whole-day closures (typhoon: Taipei City suspended work, so TWSE
# and TPEx closed). The official holiday schedule behind is_session lists
# planned holidays only, so these would look like gaps in every daily history.
UNPLANNED_CLOSURES = {
    '2026-07-10': 'https://finance.ettoday.net/news/3198381',          # 巴威颱風
    '2026-10-23': 'https://uanalyze.com.tw/articles/5914457629',      # 薔琵颱風
}
_PREVIOUS={}   # {date: (checked_at, previous session ISO date)}
_CALENDAR_DOWN=[0.0]   # monotonic time until which calendar lookups fail fast
CALENDAR_RETRY=600


def _previous_session(day):
    """Previous exchange session by the same rules as _is_session (typhoon closures included)."""
    from datetime import timedelta
    hit=_PREVIOUS.get(day)
    import time
    if hit is None or time.monotonic()-hit[0]>3600:
        cursor=day-timedelta(days=1)
        for _ in range(20):
            if _is_session(cursor):break
            cursor-=timedelta(days=1)
        else:
            raise RuntimeError('無法確認前一交易日')
        hit=_PREVIOUS[day]=(time.monotonic(),cursor.isoformat())
    return hit[1]


_CALENDAR_DOCS={}   # {key: (read_at, document)}: overrides and yearly calendars


def _calendar_read(key, default=None):
    """One database read per calendar document per hour (never the network)."""
    import time
    from app.db import get
    hit=_CALENDAR_DOCS.get(key)
    # A missing document is re-read after a minute, so a calendar stored later
    # is picked up well before the 600 s fail-fast window ends.
    if hit is None or time.monotonic()-hit[0]>(3600 if hit[1] is not None else 60):
        hit=_CALENDAR_DOCS[key]=(time.monotonic(),get(key,None))
    return default if hit[1] is None else hit[1]


def is_session(day):
    """Stored exchange calendar (jobs.recommend refreshes it before this
    report through target_day); unknown when the stored year is missing."""
    from app.services.trading_calendar import session
    state=session(day,_calendar_read)
    if state is None:raise RuntimeError('calendar unknown')
    return state


def _is_session(day):
    import time
    if day.isoformat() in UNPLANNED_CLOSURES:
        return False
    hit=_SESSIONS.get(day)
    if hit is None or time.monotonic()-hit[0]>3600:
        # After one failure, fail fast for CALENDAR_RETRY seconds instead of
        # retrying per day and per stock (each try may wait on the network).
        if time.monotonic()<_CALENDAR_DOWN[0]:
            raise RuntimeError('calendar unavailable')
        try:
            hit=_SESSIONS[day]=(time.monotonic(),is_session(day))
        except Exception:
            _CALENDAR_DOWN[0]=time.monotonic()+CALENDAR_RETRY
            raise
    return hit[1]


DAILY_WINDOW = 120   # Sessions kept for daily conditions (MA60 + volatility).


def _gap(rows, target_date):
    """(code, date) for the first problem, or (None, None) when every exchange
    session from the first row to target_date has a row and no row falls on a
    closed day. Codes: not_at_target, gap, non_session_row, calendar_unknown. Typhoon closures come from
    UNPLANNED_CLOSURES."""
    from datetime import date, timedelta
    if not rows or rows[-1].get('date')!=target_date:return 'not_at_target',None
    have={r.get('date') for r in rows}
    try:
        day=date.fromisoformat(rows[0]['date']);end=date.fromisoformat(target_date)
    except (KeyError,TypeError,ValueError):
        return 'gap',None
    while day<=end:
        try:
            open_=_is_session(day)
        except Exception:   # Calendar missing or its refresh failed (network).
            return 'calendar_unknown',day.isoformat()
        if open_ and day.isoformat() not in have:
            return 'gap',day.isoformat()
        # A row on a closed day (weekend, holiday, typhoon closure, or the
        # target itself) would count toward MA60 without being a session.
        if not open_ and day.isoformat() in have:
            return 'non_session_row',day.isoformat()
        day+=timedelta(days=1)
    return None,None


def _continuous(rows, target_date):
    return _gap(rows, target_date)[0] is None


def _window(data):
    """History limited to the last DAILY_WINDOW rows, oldest first."""
    rows=sorted([r for r in data.get('history') or [] if isinstance(r,dict) and isinstance(r.get('date'),str)],
                key=lambda r:r['date'])
    return rows[-DAILY_WINDOW:]


def _daily_problem(data, target_date):
    """None when daily conditions are usable, else a fixed reason code."""
    if data.get('adjustment_status')!='verified':return 'not_verified'
    if data.get('ma60') is None:return 'no_ma60'
    rows=_window(data)
    if len(rows)<60:return 'short_history'
    return _gap(rows,target_date)[0]


def _daily_ready(data, target_date):
    """Verified adjustment, 60 sessions and no missing session in the window."""
    return _daily_problem(data,target_date) is None


def _without_daily(data):
    # technical_history_incomplete keeps corporate_actions.attach (run again by
    # enrich() during rating) from rebuilding MA from the same gapped history.
    # daily_block keeps the original cause for the public counts (fixed code).
    reason=data.get('adjustment_reason')
    block=ADJUSTMENT_CODES.get(reason,'other') if reason and data.get('adjustment_status')!='verified' else 'history_gap'
    return {**data,'daily_block':block,'technical_history_incomplete':True,'adjustment_status':'missing',
            'adjustment_reason':'歷史日線有缺口，等待月份回補',
            'ma20':None,'ma60':None,'volatility':None}


def _checked_daily(quotes, gaps=None):
    """Keep daily technicals only on a verified, gap-free 60-session history
    (dated by each quote), rebuilding from monthly caches when possible."""
    out=[]
    for data in quotes:
        symbol=data.get('symbol','')
        day=data.get('date')
        if symbol.endswith(('.TW','.TWO')) and isinstance(day,str):
            if data.get('history'):
                # Rating re-runs corporate_actions.attach on 'history': keep it to the checked window.
                data={**data,'history':_window(data)}
            problem=_daily_problem(data,day)
            if problem:
                rebuilt,why=_repair_month_history(data,day)
                if _daily_ready(rebuilt,day):
                    data=rebuilt
                else:
                    if why=='repaired':
                        why='not_ready_after_repair'   # e.g. fewer than 60 sessions
                    if why=='adjustment_failed':
                        why='adjust:'+ADJUSTMENT_CODES.get(rebuilt.get('adjustment_reason'),'other')
                    # Counted once per stock, only when it could not be repaired.
                    gap_day=_gap(_window(data),day)[1] if problem in ('gap','non_session_row','calendar_unknown') else None
                    if gaps is not None and gap_day:
                        gaps[gap_day]=gaps.get(gap_day,0)+1
                    data={**_without_daily(data),'daily_problem':problem,'month_repair':why or 'unknown'}
        out.append(data)
    return out


# Why a month-history repair left a quote unchanged: fixed codes only,
# counted in the public missing_reasons (never symbols or raw text).
MONTH_REPAIR_CODES=('older_month_missing','all_cached_months_empty','months_source_no_data','months_no_trade','only_future_rows','duplicate_close_conflict','target_close_mismatch',
                    'snapshot_missing','not_continuous','error','adjustment_failed','repaired')


def _with_month_history(data, target_date):
    """Rebuilt quote only; see _repair_month_history."""
    return _repair_month_history(data, target_date)[0]


def _repair_month_history(data, target_date):
    """Rebuild daily technicals from the official monthly caches.

    Returns (quote, code). Uses rows up to target_date. Sessions of the
    window missing from the month caches come from the dated official market
    snapshots (all or nothing); the target-day official close (already in
    data) is appended. Any other problem returns the quote unchanged (no MA)
    with a MONTH_REPAIR_CODES code. Every failure stays within this stock."""
    try:
        return _repair(data, target_date)
    except Exception:   # Includes calendar, storage and adjustment errors.
        return data,'error'


def _repair(data, target_date):
    from datetime import date
    from app.db import get, get_many
    from jobs.refresh_history import months
    from app.providers.taiwan_official import build_result
    from app.providers.corporate_actions import attach
    symbol=data['symbol'];code,market=symbol.rsplit('.',1)
    day=date.fromisoformat(target_date)
    keys=[f'official:month:{market}:{code}:{first:%Y%m}' for first in months(day)]
    records=get_many(keys)
    # Older months must be cached. The current month may be missing or
    # behind: _snapshot_sessions fills it only if every session is found.
    if any(not records.get(k) for k in keys[1:]):return data,'older_month_missing'
    rows={};future=0
    for key in keys:
        for r in (records.get(key) or {}).get('data',[]):
            when=r.get('date','')
            if when>target_date:
                future+=1;continue
            # Same date twice: identical closes collapse, different ones stop the repair.
            if when in rows and rows[when].get('close')!=r.get('close'):return data,'duplicate_close_conflict'
            rows[when]=r
    # No usable row: tell an all-empty cache (e.g. suspended, or fetched
    # empty) apart from one holding only rows after the target date.
    if not rows:return data,'only_future_rows' if future else _empty_months_reason(market,code,day)
    close=data.get('price')
    if target_date in rows and rows[target_date].get('close')!=close:return data,'target_close_mismatch'
    rows.setdefault(target_date,{'date':target_date,'close':close,'volume':None})
    missing=[d for d in _window_sessions(min(rows),day) if d not in rows]
    filled=_snapshot_sessions(market,code,missing)
    if filled is None:return data,'snapshot_missing'
    rows.update(filled)
    ordered=sorted(rows.values(),key=lambda r:r['date'])
    # Closed-day rows are refused before the window is cut, so they can
    # never push a real session out of it; gaps only matter inside it.
    if any(not _is_session(date.fromisoformat(r['date'])) for r in ordered):return data,'not_continuous'
    ordered=ordered[-DAILY_WINDOW:]
    if not _continuous(ordered,target_date):return data,'not_continuous'
    rebuilt=build_result(symbol,ordered,data,[])
    fields=('ma20','ma60','history','volume_ratio','history_count','corporate_action_risk')
    candidate={**data,**{k:rebuilt[k] for k in fields},'technical_history_incomplete':False}
    result=attach(candidate,get)
    return result,('repaired' if result.get('adjustment_status')=='verified' else 'adjustment_failed')


def _empty_months_reason(market, code, day):
    """Why every cached month is empty, from the reasons stored when each month was fetched:
    all 'source_no_data' = the exchange lists nothing (likely suspended or delisted); otherwise
    all no_trade/empty_table = listed but no trades; any month without a stored reason (older
    caches, or a write that failed) stays the generic all_cached_months_empty."""
    from app.db import get_many
    from jobs.refresh_history import months
    from app.providers.taiwan_official import empty_month_key
    keys=[empty_month_key(market,code,first) for first in months(day)]
    found=get_many(keys)
    reasons=[(found.get(k) or {}).get('reason') for k in keys]
    if not all(reasons):return 'all_cached_months_empty'
    if all(r=='source_no_data' for r in reasons):return 'months_source_no_data'
    if all(r in ('no_trade','empty_table') for r in reasons):return 'months_no_trade'
    return 'all_cached_months_empty'


SNAPSHOT_FILL_SESSIONS=25   # At most about one month of sessions per stock.


def _window_sessions(first, target_day):
    """The last DAILY_WINDOW exchange sessions up to target_day (inclusive),
    not earlier than the first cached row `first` (ISO date), oldest first."""
    from datetime import date, timedelta
    start=date.fromisoformat(first)
    sessions=[]
    cursor=target_day
    while cursor>=start and len(sessions)<DAILY_WINDOW:
        if _is_session(cursor):
            sessions.append(cursor.isoformat())
        cursor-=timedelta(days=1)
    return sessions[::-1]


def _snapshot_sessions(market, code, days):
    """Official closes for the given sessions from the dated whole-market
    snapshots jobs.recommend stores (recommendations:prices:<market>:<date>).

    Only rows dated exactly that session with a positive close count. Returns
    {} when nothing is needed, None when any session lacks a row or more than
    SNAPSHOT_FILL_SESSIONS are needed (no partial fill, no network)."""
    from app.db import get_many
    from app.services.market_coverage import date_rows
    if not days:return {}
    if len(days)>SNAPSHOT_FILL_SESSIONS:return None
    keys={day:f'recommendations:prices:{market}:{day}' for day in days}
    docs=get_many(list(keys.values()))
    filled={}
    for day,key in keys.items():
        row=date_rows(docs.get(key) or {},day).get(code)
        if row is None:return None
        # Snapshot and monthly volumes are counted differently: never mix them.
        filled[day]={'date':day,'close':float(row['close']),'volume':None}
    return filled


def _official_close(quote, official):
    """Official target-day close: the market snapshot, else an attributable cached close."""
    if official is not None:
        return official.get(quote['symbol'])
    from app.services.market_coverage import cached_target_price
    row=cached_target_price(quote['symbol'],quote.get('date'),quote)
    return row['close'] if row else None


def refresh_cached(user, target_date=None, *, snapshots=None, deadline=None, candidates=None):
    """Bounded personal watchlist report. Reads DB caches, never calls providers.

    candidates: optional list that receives every stock's scores (research archive).
    snapshots: optional target-day market snapshots (jobs.recommend) used for
    stocks whose cached quote is not dated target_date."""
    import time
    from app.services.watchlist import watches
    from app.services.research import quotes_for
    from app.services.multifactor import rated_many, ANNUAL
    from app.services.freshness import local_now, market_usable
    symbols=[s for s in watches(user) if s.endswith(('.TW','.TWO'))][:30]
    gaps={}   # Per report: market date -> stocks it left without daily conditions.
    cached=quotes_for(symbols)
    rebuilt=0
    official=None
    if target_date and snapshots is not None:
        official=official_closes(symbols,snapshots,target_date)
        cached,rebuilt=_target_day_quotes(cached,symbols,user,target_date,snapshots,
                                          deadline if deadline is not None else time.monotonic()+120,official,gaps)
    else:
        # Manual refresh (no snapshots): same daily-history checks, by each quote's date.
        cached=_checked_daily(cached,gaps)
    quotes=rated_many(cached,user)
    rows=[]
    skipped={'missing_quote':len(symbols)-len(quotes),'stale_quote':0,'rebuilt_from_snapshot':rebuilt,
             'missing_fundamentals':0,'missing_daily_conditions':0}
    dates=[]
    # Counts of fixed reason phrases only; never symbols or account data.
    reasons={'adjustment':{},'missing_metric':{},'daily_problem':{},'month_repair':{}}
    def bump(group,key):
        reasons[group][key]=reasons[group].get(key,0)+1
    from app.services.multifactor import METRICS
    from app.db import get_many
    from app.day_trader import intraday as minute
    minute_keys=[minute.summary_key(q.get('date'),q['symbol']) for q in quotes]
    minute_keys+=[minute.thin_key(q.get('date'),q['symbol']) for q in quotes]
    minute_docs={}
    for offset in range(0,len(minute_keys),80):minute_docs.update(get_many(minute_keys[offset:offset+80]))
    minute_found=0
    # Private (stored for this user only, shown on their own 資料狀態): which tracked stock has
    # which gap. The public counters above stay codes-only.
    gaps={}
    skipped['missing_minute_bars']=skipped['unverified_minute_bars']=0
    for quote in quotes:
        if not market_usable(quote) or (target_date and quote.get('date')!=target_date):
            skipped['stale_quote']+=1
            continue
        checks=(quote.get('rating') or {}).get('checks') or []
        fundamental=_component([c for c in checks if c.get('metric') in ANNUAL|{'etf_yield','expense_pct'}])
        technical=_component([c for c in checks if c.get('metric') in {'price_ma20','ma20_ma60','volatility'}])
        if quote.get('daily_problem'):
            bump('daily_problem',quote['daily_problem'] if quote['daily_problem'] in DAILY_PROBLEMS else 'other')
            gaps.setdefault(quote['symbol'],[]).append('month:'+str(quote.get('month_repair') or quote['daily_problem']))
            why=quote.get('month_repair')
            allowed=set(MONTH_REPAIR_CODES)|{'not_ready_after_repair','unknown'}|{'adjust:'+c for c in [*ADJUSTMENT_CODES.values(),'other']}
            bump('month_repair',why if why in allowed else 'other')
        if technical is None:
            code=quote.get('daily_block')
            bump('adjustment',code if code in ADJUSTMENT_CODES.values() or code=='other'
                 else ADJUSTMENT_CODES.get(quote.get('adjustment_reason'),'other'))
        for c in checks:
            if type(c.get('passed')) is not bool:
                bump('missing_metric',c.get('metric') if c.get('metric') in METRICS else 'other')
        skipped['missing_fundamentals']+=int(fundamental is None)
        skipped['missing_daily_conditions']+=int(technical is None)
        session=minute_docs.get(minute.summary_key(quote['date'],quote['symbol']))
        minute_found+=int(bool(session))
        intraday_ok=bool(session) and minute.verified(session,quote['date'],_official_close(quote,official))
        intraday_score=minute.score(session)[0] if intraday_ok else None
        if not session:
            thin=minute_docs.get(minute.thin_key(quote['date'],quote['symbol']))
            gaps.setdefault(quote['symbol'],[]).append('minute:thin_session' if minute.is_thin(thin,quote['date'])
                                                       else 'minute:missing')
        elif not intraday_ok:
            gaps.setdefault(quote['symbol'],[]).append('minute:unverified')
        skipped['missing_minute_bars']+=int(not session)
        skipped['unverified_minute_bars']+=int(bool(session) and not intraday_ok)
        rows.append({'symbol':quote['symbol'],'name':quote.get('name',quote['symbol']),
                     'fundamental_score':fundamental,'technical_score':technical,
                     'fundamental_complete':fundamental is not None,'technical_complete':technical is not None,
                     'intraday_verified':intraday_ok,'intraday_score':intraday_score,
                     'signal':(quote.get('rating') or {}).get('grade','資料不足')})
        dates.append(quote['date'])
    # Public: up to five market dates (no symbols) that broke a daily history.
    reasons['gap_dates']=dict(sorted(gaps.items())[:5])
    report=rank_four_modes(rows)
    report.update(as_of=target_date or (min(dates) if dates else None),
                  generated_at=local_now().isoformat(),scope='personal_watchlist',
                  scope_label='個人追蹤清單（最多30檔台股）；非全市場排名',
                  symbols_checked=len(symbols),skipped=skipped,missing_reasons=reasons,gaps=gaps,
                  score_basis='依個人已啟用條件的權重計算通過率；未通過條件仍可列入研究排序，並非買入建議。',
                  mode_messages={'combined':'需要完整基本面與日線條件。',
                                 'long_term':'需要完整基本面條件。',
                                 'swing':'需要完整日線條件。',
                                 'intraday':'需要該交易日已核對收盤價的元大1分K。'},
                  # No minute summary stored at all = feed not delivered yet;
                  # summaries that fail verification = ordinary data gap.
                  mode_status={'intraday':'awaiting_minute_feed'} if rows and not minute_found else {})
    put('four_rankings:latest:'+user,report)
    if candidates is not None:candidates.extend(rows)
    return report

def summary(report):
    if not report or not report.get("as_of"):return None
    lines = ["股海燈塔｜四模式研究排名", "行情日 " + str(report["as_of"])]
    if report.get("scope") == "personal_watchlist":
        lines.append("僅個人追蹤清單，非全市場。")
    elif report.get("scope_label"):
        lines.append(report["scope_label"])
    missing = []
    awaiting = []
    for mode, label in LABELS.items():
        rows = report.get("rankings", {}).get(mode, [])
        if rows:
            lines.append(label + "：" + "、".join(row['symbol'] for row in rows[:10]))
        elif empty_reason(report, mode) == AWAITING_MINUTE_FEED:
            awaiting.append(label)
        else:
            missing.append(label)
    if missing:
        lines.append('、'.join(missing) + '：資料不足，暫不排名。')
    if awaiting:
        lines.append('、'.join(awaiting) + '：' + AWAITING_MINUTE_FEED + '。')
    text="\n".join(lines)
    if len(text)>4900:raise ValueError("LINE message too long")
    return text
