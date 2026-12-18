"""Continue official Taiwan monthly history separately from quote refreshes."""
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import pandas as pd
from app.db import get,put,init_db,leased,get_many
from app.providers.taiwan_official import month


def months(today):
    first=today.replace(day=1)
    return [(pd.Timestamp(first)-pd.offsets.MonthBegin(i)).date() for i in range(4)]


MAX_REQUESTS=int(os.getenv('HISTORY_MAX_REQUESTS','6'))   # TWSE/TPEx: one request per host every 3 s
SECONDS=float(os.getenv('HISTORY_SECONDS','24'))


def last_closed_session(now, read):
    """Most recent session whose official monthly row should exist (after
    15:00 Taipei on a session day, else the previous session). None when the
    stored calendar cannot tell."""
    from datetime import timedelta
    from app.services.trading_calendar import session
    day=now.date() if now.hour>=15 else now.date()-timedelta(days=1)
    return last_session_on_or_before(day,None,read)


def last_session_on_or_before(day, floor, read):
    """Latest session in [floor, day]; None if none or the calendar is unknown."""
    from datetime import timedelta
    from app.services.trading_calendar import session
    for _ in range(40):
        if floor is not None and day<floor:return None
        state=session(day,read)
        if state is None:return None
        if state:return day
        day-=timedelta(days=1)
    return None


def expected_last_rows(plan, latest, read):
    """{month first day: ISO date of the last session its cache should hold}.

    Bounded by the latest closed session; months with no session yet (or an
    unknown calendar) are left out and fall back to plain expiry."""
    from datetime import timedelta
    out={}
    if latest is None:return out
    for i,first in enumerate(plan):
        month_end=(plan[i-1] if i else (first+timedelta(days=32)).replace(day=1))-timedelta(days=1)
        day=last_session_on_or_before(min(month_end,latest),first,read)
        if day is not None:out[first]=day.isoformat()
    return out


def published_at(iso_day):
    """Epoch seconds of 15:00 Taipei on that day (monthly rows appear after the close)."""
    from datetime import date, datetime as dt, time as clock
    return dt.combine(date.fromisoformat(iso_day),clock(15),ZoneInfo('Asia/Taipei')).timestamp()


def month_priority(plan, records, expected, now_ts):
    """(rank, month) work items, most useful first.

    0 current month behind its expected last session; 1 an older month cached
    part-way; 2 a missing month; 3 ordinary expiry (current 1 h, older 7 days).
    A month already holding its expected last session is only refreshed by
    expiry, so a month that ends early is never fetched in a loop."""
    out=[]
    for i,first in enumerate(plan):
        record=records.get(first)
        if not record:
            out.append((2,first));continue
        last=max((r.get('date','') for r in record.get('data',[]) if isinstance(r,dict)),default='')
        want=expected.get(first)
        # Behind only if fetched before that session's close was published:
        # a month fetched later that still lacks it (suspension, no trade)
        # waits for ordinary expiry instead of being fetched every run.
        if want is not None and last<want and record.get('at',0)<published_at(want):
            out.append((0 if i==0 else 1,first));continue
        if now_ts-record.get('at',0)>=(3600 if i==0 else 7*86400):
            out.append((3,first))
    return sorted(out,key=lambda item:(item[0],plan.index(item[1])))


def run():
    init_db()
    with leased('history:worker',90) as owned:
        if not owned:return {'state':'busy'}
        from app.services.data_queue import requested
        from app.services.accounts import member_users
        from app.services.watchlist import watches
        symbols=list(dict.fromkeys(list(requested())+[s for u in member_users() for s in watches(u)]))
        symbols=[s for s in symbols if s.endswith(('.TW','.TWO'))]
        if not symbols:return {'state':'idle','attempted':0}
        local=datetime.now(ZoneInfo('Asia/Taipei'));today=local.date();now=time.time()
        plan=months(today)
        calendar={}
        def read(key,default=None):
            if key not in calendar:calendar[key]=get(key,default)
            return calendar[key]
        try:
            latest=last_closed_session(local,read)
            expected=expected_last_rows(plan,latest,read)
        except Exception:
            latest,expected=None,{}   # Calendar unreadable: plain expiry order.
        # Same-month rank-3 refreshes of fresh complete months are skipped.
        # Read every tracked symbol's months once, then fetch in priority
        # order across symbols (lagging current months first), round-robin
        # from the cursor so no symbol is starved.
        cursor=get('history:cursor',{}).get('cursor',0)%len(symbols)
        ordered=symbols[cursor:]+symbols[:cursor]
        keys={(s,d):f"official:month:{s.rsplit('.',1)[1]}:{s.rsplit('.',1)[0]}:{d:%Y%m}" for s in ordered for d in plan}
        cached={}
        values=list(keys.values())
        for offset in range(0,len(values),80):cached.update(get_many(values[offset:offset+80]))
        work=[]
        for position,symbol in enumerate(ordered):
            if now<get('history:state:'+symbol,{}).get('next_attempt',0):continue
            records={d:cached.get(keys[(symbol,d)]) for d in plan}
            for rank,first in month_priority(plan,records,expected,now):
                work.append((rank,position,symbol,first))
        work.sort(key=lambda item:(item[0],item[1]))
        attempted=completed=0;started=time.monotonic();by_rank={}
        touched=set();failed=set()
        for rank,position,symbol,first in work:
            if attempted>=MAX_REQUESTS or time.monotonic()-started>SECONDS:break
            if symbol in failed:continue
            code,market=symbol.rsplit('.',1)
            attempted+=1;by_rank[rank]=by_rank.get(rank,0)+1
            try:
                month(code,market,first,today);completed+=1;touched.add(symbol)
            except Exception:
                failed.add(symbol)
                put('history:state:'+symbol,{'next_attempt':now+300,'state':'partial'})
            put('history:cursor',{'cursor':(cursor+position+1)%len(symbols)})
        for symbol in touched-failed:
            cached_quote=get('quote:'+symbol)
            if cached_quote:
                from app.providers.taiwan_official import refresh_cached_history
                from app.providers.fundamentals import attach
                from app.services.analysis import enrich
                rebuilt=refresh_cached_history(cached_quote)
                if rebuilt!=cached_quote:put('quote:'+symbol,enrich(attach(rebuilt)))
            put('history:state:'+symbol,{'next_attempt':0,'state':'finished'})
        pending=len(work)-attempted
        result={'state':'partial' if completed<attempted or pending>0 else 'finished','attempted':attempted,
                'completed':completed,'pending':pending,'by_priority':{str(k):v for k,v in sorted(by_rank.items())},
                'latest_session':latest.isoformat() if latest else None}
        put('jobs:history',result);return result


if __name__=='__main__':print(run())
