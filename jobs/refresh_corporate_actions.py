"""Bounded free event downloads sharing the existing FinMind daily budget.

Technical averages need event coverage up to the latest trading day, so every
feed must be re-checked once per day. Two of the four feeds are whole-market
catalogs: they are fetched once per day and shared by every symbol. Only the
two per-company feeds are fetched per symbol, tracked/requested symbols first.
A feed whose coverage already reaches the certifiable end date is skipped.

Coverage is certified through today only for downloads made at or after
CERTIFY_HOUR (Taipei); an earlier download certifies through yesterday, so a
morning fetch cannot vouch for events the provider publishes later that day.
"""
import os, time, re
from datetime import timedelta
from app.db import init_db, get, get_many, put, leased
from app.providers.annual_free import FINMIND
from app.providers.corporate_actions import (FEEDS, CATALOG_FEEDS, CATALOG_CONTRACT, CATALOG_SINCE, FEED_CONTRACT, SYMBOL_FEEDS, catalog_key,
                                             compact, compact_catalog, feed_state, request_parameters)
from app.providers.bounded_http import fetch_json
from app.providers.finmind_batch import SourceRejected
from app.providers.source_errors import describe
from app.services.freshness import local_now
from app.services.data_queue import requested, source_slot
from app.services.accounts import member_users
from app.services.watchlist import watched_symbols
from app.providers.date_windows import covers
from app.services.finmind_budget import DAILY as FINMIND_DAILY

MAX_REQUESTS_CAP = 30
CERTIFY_HOUR = 18
CORPORATE_DAILY_SHARE = 40
COOLDOWN_CODES = ('http_401', 'http_403', 'http_429')


def certified_end(now):
    """Last calendar day a download made at `now` (Taipei) may vouch for."""
    return now.date() if now.hour >= CERTIFY_HOUR else now.date() - timedelta(days=1)


def _coverage_end(state):
    ends=[w.get('end','') for w in (state or {}).get('coverage_windows',[]) if isinstance(w,dict)]
    return max(ends) if ends else ''


def _int_env(name, default):
    try:
        return int(os.getenv(name, '').strip() or default)
    except ValueError:
        return default


def priority_set(priority, normalize):
    return {normalize(s) for s in priority if s and s.strip()}


def _ordered_symbols(symbols):
    """Requested, watched and operator symbols plus one rotating market symbol.
    Return (ordered, priority, market_symbol, market_cursor, universe, normalize)."""
    market_symbol=market_cursor=universe=None
    if symbols is None:
        priority=list(requested())+watched_symbols(member_users())+os.getenv('ANNUAL_SYMBOLS','').split(',')
        from app.providers.universe import load
        universe=sorted(s for s in load() if s.endswith(('.TW','.TWO')))
        if universe:
            market_cursor=get('corporate:market_cursor',{}).get('value',0)%len(universe)
            market_symbol=universe[market_cursor]
    else:
        priority=list(symbols)
    from app.providers.market import normalize
    ordered=[]
    for s in priority+([market_symbol] if market_symbol else []):
        s=normalize(s) if s and s.strip() else ''
        if re.fullmatch(r'\d{4,6}[A-Z]?\.(TW|TWO)',s) and s not in ordered:ordered.append(s)
    return ordered,priority,market_symbol,market_cursor,universe,normalize


def recently_failed(state, now):
    return bool(state.get('last_failure')) and now-state.get('attempted_at',0)<86400


def _symbol_tasks(ordered, states, tier, now):
    """Within each tier, feeds that failed in the last day go last, then the
    oldest coverage and the least recent attempt go first, so a symbol
    that keeps failing cannot starve the rest; failures wait an hour."""
    return sorted(((s,f) for s in ordered for f in SYMBOL_FEEDS),
                  key=lambda t:(tier[t[0]],recently_failed(states[t],now),_coverage_end(states[t]),
                                states[t].get('attempted_at',0),ordered.index(t[0])))


def _blocked_reason(count, limit, started, seconds, now):
    """Global gates checked before each request, in this order. Return a stop reason or None."""
    if count>=limit:return 'request_limit'
    if time.monotonic()-started>seconds:return 'time_budget'
    # Another worker may pause FinMind while this one runs: re-read the
    # shared cooldown before each request.
    cooldown_until=(get('annual:source:finmind',{}) or {}).get('next_attempt',0)
    if now < cooldown_until:return 'source_cooldown'
    # Corporate events may use at most CORPORATE_DAILY_SHARE of the shared
    # 100-request FinMind day, so other backfills keep a floor.
    if not source_slot('finmind_corporate',CORPORATE_DAILY_SHARE):return 'corporate_share'
    if not source_slot('finmind',FINMIND_DAILY):return 'source_quota'
    return None


def _summary(*, ordered, states, tier, tasks, checked, stale, refreshed, start, end, stop_reason,
             failed, count, failure_details, skipped_fresh, started, loop_started, loop_ended):
    """Result of one run. Return (result, catalog_invalid symbols)."""
    # Stale feeds not refreshed in this run, plus feeds not reached at all.
    pending=stale-refreshed+(len(tasks)-checked)
    priority_pending=sum(1 for (symbol,feed),state in states.items()
                         if tier[symbol]==0 and not (state.get('feed_contract')==FEED_CONTRACT and
                                                     covers(state.get('coverage_windows',[]),start,end)))
    catalogs={f:get(catalog_key(f),{}) or {} for f in CATALOG_FEEDS}
    catalogs_ok=all(c.get('status')=='ok' and c.get('catalog_contract')==CATALOG_CONTRACT and
                    covers(c.get('coverage_windows',[]),start,end) for c in catalogs.values())
    # Companies whose catalog rows failed validation stay unverified; more
    # requests cannot fix that, so they are reported and skipped by rotation.
    catalog_invalid=sorted({s for s in ordered for c in catalogs.values() if s.split('.')[0] in (c.get('invalid') or [])})
    limited=(priority_pending>0 or not catalogs_ok) and stop_reason is not None
    result={'state':'partial' if failed else 'limited' if limited else 'finished',
            'priority_pending_feeds':priority_pending,'certified_end':end,'action_requests':count,'failed_feeds':failed,
            'failure_details':failure_details,'skipped_fresh':skipped_fresh,'pending_feeds':pending,
            'symbols':len(ordered),'stop_reason':stop_reason,
            'phase_seconds':{'prepare':round(loop_started-started,2),'requests':round(loop_ended-loop_started,2)},'catalog_invalid_symbols':catalog_invalid[:20]}
    return result,catalog_invalid


def run(symbols=None, max_requests=None, seconds=None):
    init_db(); token=os.getenv('FINMIND_TOKEN','').strip()
    if not token:return {'state':'not_configured','action_requests':0}
    if max_requests is None:max_requests=_int_env('CORPORATE_MAX_REQUESTS',6)
    if seconds is None:seconds=_int_env('CORPORATE_SECONDS',35)
    limit=max(1,min(int(max_requests),MAX_REQUESTS_CAP))
    moment=local_now();today=moment.date();start=str(today-timedelta(days=180));end=str(certified_end(moment))
    now=time.time();started=time.monotonic();count=failed=0;failure_details=[]
    skipped_fresh=refreshed=0;stop_reason=None;stale=0
    with leased('corporate:worker',180) as owned:
        if not owned:return {'state':'busy','action_requests':0}
        ordered,priority,market_symbol,market_cursor,universe,normalize=_ordered_symbols(symbols)
        if not ordered:return {'state':'idle','action_requests':0}
        tier={s:(1 if s==market_symbol and s not in priority_set(priority,normalize) else 0) for s in ordered}
        # One batched read instead of one round trip per feed.
        keys=[catalog_key(f) for f in CATALOG_FEEDS]+[
            'corporate:feed:'+s+':'+f for s in ordered for f in SYMBOL_FEEDS]
        docs={}
        for offset in range(0,len(keys),80):docs.update(get_many(keys[offset:offset+80]))
        states={(s,f):docs.get('corporate:feed:'+s+':'+f) or {} for s in ordered for f in SYMBOL_FEEDS}
        symbol_tasks=_symbol_tasks(ordered,states,tier,now)
        # Shared catalogs first: one request each serves every symbol.
        tasks=[(None,f) for f in CATALOG_FEEDS]+symbol_tasks
        checked=0;failed_symbols=set();loop_started=time.monotonic()
        for symbol,feed in tasks:
            checked+=1
            key=catalog_key(feed) if symbol is None else 'corporate:feed:'+symbol+':'+feed
            old=(docs.get(key) or {}) if symbol is None else states[(symbol,feed)]
            if covers(old.get('coverage_windows',[]),start,end) and old.get('status')=='ok' and (
                    old.get('feed_contract')==FEED_CONTRACT if symbol is not None
                    else old.get('catalog_contract')==CATALOG_CONTRACT):
                skipped_fresh+=1;continue
            stale+=1
            if now < old.get('next_attempt',0):continue
            blocked=_blocked_reason(count,limit,started,seconds,now)
            if blocked:stop_reason=blocked;checked-=1;stale-=1;break
            count+=1
            put(key,{**old,'next_attempt':now+3600,'attempted_at':now})
            # Catalogs are requested from CATALOG_SINCE so a valid answer is never empty.
            params=request_parameters(feed, symbol or '0000.TW', min(start,CATALOG_SINCE) if symbol is None else start, end)
            try:
                payload=fetch_json(FINMIND,params,headers={'Authorization':'Bearer '+token},
                    max_bytes=(2097152 if symbol is None else 262144),seconds=(10 if symbol is None else 6))
                if not isinstance(payload,dict) or payload.get('status')!=200:
                    raise SourceRejected(payload.get('status') if isinstance(payload,dict) else None)
                window={'start':start,'end':end,'at':now}
                if symbol is None:
                    events,invalid=compact_catalog(feed,payload.get('data'),start,end)
                    put(key,{'status':'ok','events':events,'invalid':invalid,'coverage_windows':[window],
                             'catalog_contract':CATALOG_CONTRACT,'source':'FinMind / '+feed,'as_of':end,'next_attempt':0,
                             'attempted_at':now})
                else:
                    events=compact(feed,payload.get('data'),symbol,start,end)
                    states[(symbol,feed)]={'status':'ok','events':events,'coverage_windows':[window],'feed_contract':FEED_CONTRACT,
                             'source':'FinMind / '+feed,'as_of':end,'next_attempt':0,'attempted_at':now}
                    put(key,states[(symbol,feed)])
                refreshed+=1
            except Exception as exc:
                failed+=1
                if symbol is not None:failed_symbols.add(symbol)
                code=describe(exc,'除權息事件')['error_code']
                failure_details.append({'error_code':code})
                # Retain the old verified interval, but never extend it after failure.
                put(key,{**old,'next_attempt':now+3600,'attempted_at':now,'last_failure':type(exc).__name__})
                if code in COOLDOWN_CODES:
                    put('annual:source:finmind',{'next_attempt':now+86400})
                    stop_reason='source_cooldown';break
        loop_ended=time.monotonic()
        result,catalog_invalid=_summary(ordered=ordered,states=states,tier=tier,tasks=tasks,checked=checked,
            stale=stale,refreshed=refreshed,start=start,end=end,stop_reason=stop_reason,failed=failed,count=count,
            failure_details=failure_details,skipped_fresh=skipped_fresh,started=started,
            loop_started=loop_started,loop_ended=loop_ended)
        # Advance past the rotating market symbol once covered, or after a
        # failed attempt (it is retried on a later rotation).
        market_failed=market_symbol in failed_symbols or market_symbol in catalog_invalid
        if market_symbol and (market_failed or all(covers(feed_state(get,market_symbol,f).get('coverage_windows',[]),start,end) for f in FEEDS)):
            put('corporate:market_cursor',{'value':(market_cursor+1)%len(universe)})
        put('jobs:corporate_actions',result)
        return result


if __name__ == '__main__':print(run())
