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
REBUILD_EXTRA=float(os.getenv('HISTORY_REBUILD_EXTRA','15'))   # quote rebuilds may run this much past SECONDS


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


def _rebuild(symbol):
    """Rebuild the cached quote's technicals from the month caches.

    Returns rebuilt, up_to_date, quote_behind (the quote's own refresh reads
    the months later) or no_quote, which end the job for this symbol; or
    months_incomplete, months_behind_quote, no_history_rows, close_conflict
    or not_rebuilt, which keep it pending (the run stays partial)."""
    from app.providers.taiwan_official import refresh_cached_history
    from app.providers.fundamentals import attach
    from app.services.analysis import enrich
    cached_quote=get('quote:'+symbol)
    if not cached_quote:return 'no_quote'
    rebuilt=refresh_cached_history(cached_quote)
    if rebuilt!=cached_quote:
        put('quote:'+symbol,enrich(attach(rebuilt)));return 'rebuilt'
    code,market=symbol.rsplit('.',1)
    today=datetime.now(ZoneInfo('Asia/Taipei')).date()
    records=get_many([f'official:month:{market}:{code}:{first:%Y%m}' for first in months(today)])
    if len(records)<len(months(today)) or not all(records.values()):return 'months_incomplete'
    if max(r.get('at',0) for r in records.values())<=cached_quote.get('history_cache_stamp',0):return 'up_to_date'
    day=cached_quote.get('date','')
    every=[r for record in records.values() for r in record.get('data',[]) if isinstance(r,dict)]
    upto=[r for r in every if r.get('date','')<=day]
    if not upto:return 'no_history_rows'
    latest=max(upto,key=lambda r:r['date'])
    if latest['date']==day and latest.get('close')!=cached_quote.get('price'):return 'close_conflict'
    if latest['date']<day:return 'months_behind_quote'
    # The month rows are newer than the quote: its own refresh reads them.
    if any(r.get('date','')>day for r in every):return 'quote_behind'
    return 'not_rebuilt'


TRANSIENT={'ReadTimeout','ConnectTimeout','Timeout','TimeoutError','ConnectionError','ChunkedEncodingError'}


def _has(rows, day):
    return any(isinstance(r,dict) and r.get('date')==day for r in (rows or []))


def run():
    init_db()
    started=time.monotonic()   # The whole run, reads included, shares one budget.
    def late(extra=0):return time.monotonic()-started>SECONDS+extra
    # Longer than the whole run (reads, fetches, rebuilds), so a second worker cannot overlap it.
    with leased('history:worker',max(90,int(SECONDS+REBUILD_EXTRA)+30)) as owned:
        if not owned:return {'state':'busy'}
        from app.services.data_queue import requested
        from app.services.accounts import member_users
        from app.services.watchlist import watched_symbols
        watched=set(watched_symbols(member_users()))
        symbols=list(dict.fromkeys(list(requested())+sorted(watched)))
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
        cursor=get('history:cursor',{}).get('cursor',0)%len(symbols)
        ordered=symbols[cursor:]+symbols[:cursor]
        keys={(s,d):f"official:month:{s.rsplit('.',1)[1]}:{s.rsplit('.',1)[0]}:{d:%Y%m}" for s in ordered for d in plan}
        state_keys=['history:state:'+s for s in ordered]
        cached={};states={}
        values=list(keys.values())+state_keys
        for offset in range(0,len(values),80):
            if late():return _save({'state':'partial','stop_reason':'budget_during_reads','attempted':0,
                                    'latest_session':latest.isoformat() if latest else None})
            batch=get_many(values[offset:offset+80])
            cached.update({k:v for k,v in batch.items() if k.startswith('official:')})
            states.update({k:v for k,v in batch.items() if k.startswith('history:')})
        def state(symbol):return states.get('history:state:'+symbol) or {}
        work=[];cooling=set()
        for position,symbol in enumerate(ordered):
            if now<state(symbol).get('next_attempt',0):
                cooling.add(symbol);continue
            records={d:cached.get(keys[(symbol,d)]) for d in plan}
            for rank,first in month_priority(plan,records,expected,now):
                work.append([rank,0,position,symbol,first])
        # Fair order within a rank: members' tracked stocks (the four-mode
        # report) first, then one month per symbol per turn.
        turns={}
        for item in sorted(work,key=lambda item:(item[0],item[2],plan.index(item[4]))):
            item[1]=turns[(item[0],item[3])]=turns.get((item[0],item[3]),-1)+1
        work=[tuple(item) for item in work]
        # Rank 3 is ordinary expiry (current month hourly, older months weekly). When the month
        # already holds its expected last session, that is a routine re-check, never missing
        # data, so it neither counts as pending nor keeps the run partial.
        def routine(item):
            rank,_,_,symbol,first=item
            want=expected.get(first)
            return rank==3 and (want is None or _has((cached.get(keys[(symbol,first)]) or {}).get('data'),want))
        # Within rank 3, a month still missing its expected session goes before a routine
        # re-check (2026-12-30 18:20: 9 of 16 requests went to rank 3, 3 gaps left pending).
        # A re-check overdue by twice its expiry is not deferred, so it cannot starve.
        def deferred(item):
            if not routine(item):return False
            record=cached.get(keys[(item[3],item[4])]) or {}
            ttl=3600 if item[4]==plan[0] else 7*86400
            return now-record.get('at',0)<2*ttl
        work.sort(key=lambda item:(item[0],deferred(item),item[3] not in watched,item[1],item[2]))
        counts={'network':0,'cache_hits':0,'repaired':0,'still_missing':0,'verified_empty':0,'failed':0,'timeout_retries':0}
        attempted=0;by_rank={};done=set();unresolved=set();failed=set();failed_reasons={};repaired_by_rank={}
        rebuild={s for s in ordered if state(s).get('rebuild')}   # left over from earlier runs
        queued={(item[3],item[4]) for item in work}
        # Gaps that are not work this run: a month fetched after the close
        # that still lacks its expected session waits for ordinary expiry
        # (no refetch loop) but stays reported until the row appears.
        waiting={(s,d) for s in ordered if s not in cooling for d in plan
                 if expected.get(d) and cached.get(keys[(s,d)]) and (s,d) not in queued
                 and not _has((cached.get(keys[(s,d)]) or {}).get('data'),expected[d])}
        # A month that timed out goes once more into this run's queue, after the real gaps (the request
        # limit still applies): 2026-12-30 one ReadTimeout left its symbol failed and pending.
        queue=list(work);again={};retried=set()
        for item in queue:
            rank,turn,position,symbol,first=item
            # Leave room for the quote rebuilds below within the step's 65 s.
            if attempted>=MAX_REQUESTS or late():break
            if symbol in failed:continue
            if item in again:
                # The source cache marks the key as failing for 5 minutes; only this one retry,
                # made now that the request limit allows it, goes past that.
                put(keys[(symbol,first)]+':failure',{'until':0})
                retried.add(item);counts['timeout_retries']+=1
            code,market=symbol.rsplit('.',1)
            want=expected.get(first)
            # A lagging month must be fetched again even inside its TTL:
            # a copy fetched before the close was published cannot hold it.
            floor=published_at(want) if rank in (0,1) and want else None
            attempted+=1;by_rank[rank]=by_rank.get(rank,0)+1
            report={}
            if symbol not in rebuild:
                # Persisted before the call: month() may write the cache and
                # the run may then stop; the next run still rebuilds.
                rebuild.add(symbol)
                states['history:state:'+symbol]={**state(symbol),'rebuild':True}
                put('history:state:'+symbol,states['history:state:'+symbol])
            try:
                rows=month(code,market,first,today,min_fetched_at=floor,report=report)
            except Exception as exc:
                if type(exc).__name__ in TRANSIENT and item not in again:
                    again[item]=type(exc).__name__
                    # After the real gaps, before the deferred routine re-checks.
                    here=queue.index(item)
                    at=next((j for j in range(here+1,len(queue)) if deferred(queue[j])),len(queue))
                    queue.insert(at,item)
                    put('history:cursor',{'cursor':(cursor+position+1)%len(symbols)})
                    continue
                counts['failed']+=1;failed.add(symbol)
                # Exception class only: messages may carry source text.
                failed_reasons[type(exc).__name__]=failed_reasons.get(type(exc).__name__,0)+1
                states['history:state:'+symbol]={**state(symbol),'next_attempt':now+300}
                put('history:state:'+symbol,states['history:state:'+symbol])
                if item not in again:put('history:cursor',{'cursor':(cursor+position+1)%len(symbols)})
                continue
            if report.get('source')=='network':
                counts['network']+=1
                if not rows:counts['verified_empty']+=1
            else:
                counts['cache_hits']+=1
            if want and not _has(rows,want):
                # Official month still lacks the expected session (suspension,
                # no trade, late publish): it waits for ordinary expiry.
                counts['still_missing']+=1;unresolved.add(item)
            else:
                if want and not _has(report.get('previous'),want):
                    counts['repaired']+=1;repaired_by_rank[rank]=repaired_by_rank.get(rank,0)+1
                done.add(item)
            if item not in again:put('history:cursor',{'cursor':(cursor+position+1)%len(symbols)})
        for item in again:
            if item in retried or item[3] in failed:continue
            # The retry never got its turn (request or time limit): failed, as without a retry.
            symbol=item[3];counts['failed']+=1;failed.add(symbol)
            failed_reasons[again[item]]=failed_reasons.get(again[item],0)+1
            states['history:state:'+symbol]={**state(symbol),'next_attempt':now+300}
            put('history:state:'+symbol,states['history:state:'+symbol])
        rebuilt=0;outcomes={};rebuild_unattempted=0
        for symbol in sorted(rebuild,key=lambda s:(s not in watched,s)):
            if late(REBUILD_EXTRA):   # the persisted flag lets the next run resume
                rebuild_unattempted+=1;continue
            outcome=_rebuild(symbol);outcomes[outcome]=outcomes.get(outcome,0)+1
            if outcome=='rebuilt':rebuilt+=1
            if outcome in ('rebuilt','up_to_date','quote_behind','no_quote',None):
                states['history:state:'+symbol]={**state(symbol),'rebuild':False}
                put('history:state:'+symbol,states['history:state:'+symbol])
        rebuild_pending=sum(1 for s in rebuild if state(s).get('rebuild'))
        remaining={item[3] for item in work if item not in done}|{s for s,d in waiting}
        for symbol in ordered:
            old=state(symbol)
            label='partial' if symbol in remaining or symbol in failed or old.get('rebuild') or symbol in cooling else 'finished'
            if old.get('state')!=label and symbol not in cooling:
                put('history:state:'+symbol,{**old,'state':label,'next_attempt':old.get('next_attempt',0) if symbol in failed else 0})
        left=[item for item in work if item not in done and item not in unresolved]
        pending=sum(1 for item in left if not routine(item))
        routine_due=len(left)-pending
        finished=not (pending or failed or cooling or rebuild_pending or unresolved or waiting)
        result={'state':'finished' if finished else 'partial','attempted':attempted,
                'completed':len(done),'pending':pending,'routine_due':routine_due,
                'unresolved':len(unresolved)+len(waiting),
                'rebuild_outcomes':outcomes,
                'cooling_symbols':len(cooling),'rebuilt':rebuilt,'rebuild_pending':rebuild_pending,**counts,
                'by_priority':{str(k):v for k,v in sorted(by_rank.items())},
                **({'failed_reasons':dict(sorted(failed_reasons.items()))} if failed_reasons else {}),
                'repaired_by_priority':{str(k):v for k,v in sorted(repaired_by_rank.items())},
                'pending_by_priority':{str(r):sum(1 for item in left if item[0]==r and not routine(item))
                                       for r in sorted({item[0] for item in left if not routine(item)})},
                'rebuild_unattempted':rebuild_unattempted,
                'latest_session':latest.isoformat() if latest else None}
        return _save(result)


def _save(result):
    put('jobs:history',result);return result


if __name__=='__main__':print(run())
