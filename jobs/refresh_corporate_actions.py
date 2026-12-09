"""Bounded free event downloads sharing the existing FinMind daily budget.

Technical averages need event coverage up to the latest trading day, so every
feed must be re-checked once per day. Two of the four feeds are whole-market
catalogs: they are fetched once per day and shared by every symbol. Only the
two per-company feeds are fetched per symbol, tracked/requested symbols first.
A feed whose coverage already reaches today is skipped.
"""
import os, time, re
from datetime import timedelta
from app.db import init_db, get, put, leased
from app.providers.annual_free import FINMIND
from app.providers.corporate_actions import (FEEDS, CATALOG_FEEDS, SYMBOL_FEEDS, catalog_key, compact,
                                             compact_catalog, feed_state, request_parameters)
from app.providers.bounded_http import fetch_json
from app.providers.finmind_batch import SourceRejected
from app.providers.source_errors import describe
from app.services.freshness import local_now
from app.services.data_queue import requested, source_slot
from app.services.accounts import member_users
from app.services.watchlist import watches
from app.providers.date_windows import covers

MAX_REQUESTS_CAP = 30


def _int_env(name, default):
    try:
        return int(os.getenv(name, '').strip() or default)
    except ValueError:
        return default


def run(symbols=None, max_requests=None, seconds=None):
    init_db(); token=os.getenv('FINMIND_TOKEN','').strip()
    if not token:return {'state':'not_configured','action_requests':0}
    if max_requests is None:max_requests=_int_env('CORPORATE_MAX_REQUESTS',6)
    if seconds is None:seconds=_int_env('CORPORATE_SECONDS',35)
    limit=max(1,min(int(max_requests),MAX_REQUESTS_CAP))
    today=local_now().date();start=str(today-timedelta(days=180));end=str(today)
    now=time.time();started=time.monotonic();count=failed=0;failure_details=[]
    skipped_fresh=refreshed=0;stop_reason=None;stale=0
    with leased('corporate:worker',180) as owned:
        if not owned:return {'state':'busy','action_requests':0}
        market_symbol=None
        if symbols is None:
            priority=list(requested())+[s for u in member_users() for s in watches(u)]+os.getenv('ANNUAL_SYMBOLS','').split(',')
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
        if not ordered:return {'state':'idle','action_requests':0}
        # Shared catalogs first: one request each serves every symbol.
        tasks=[(None,f) for f in CATALOG_FEEDS]+[(s,f) for s in ordered for f in SYMBOL_FEEDS]
        checked=0
        for symbol,feed in tasks:
            checked+=1
            key=catalog_key(feed) if symbol is None else 'corporate:feed:'+symbol+':'+feed
            old=get(key,{}) or {}
            if covers(old.get('coverage_windows',[]),start,end) and old.get('status')=='ok':
                skipped_fresh+=1;continue
            stale+=1
            if now < old.get('next_attempt',0):continue
            if count>=limit:stop_reason='request_limit';checked-=1;stale-=1;break
            if time.monotonic()-started>seconds:stop_reason='time_budget';checked-=1;stale-=1;break
            if now < get('annual:source:finmind',{}).get('next_attempt',0):stop_reason='source_cooldown';checked-=1;stale-=1;break
            if not source_slot('finmind',100):stop_reason='source_quota';checked-=1;stale-=1;break
            count+=1
            put(key,{**old,'next_attempt':now+3600})
            params=request_parameters(feed, symbol or '0000.TW', start, end)
            try:
                payload=fetch_json(FINMIND,params,headers={'Authorization':'Bearer '+token},
                    max_bytes=(2097152 if symbol is None else 262144),seconds=(10 if symbol is None else 6))
                if not isinstance(payload,dict) or payload.get('status')!=200:
                    raise SourceRejected(payload.get('status') if isinstance(payload,dict) else None)
                window={'start':start,'end':end,'at':now}
                if symbol is None:
                    events,invalid=compact_catalog(feed,payload.get('data'),start,end)
                    put(key,{'status':'ok','events':events,'invalid':invalid,'coverage_windows':[window],
                             'source':'FinMind / '+feed,'as_of':end,'next_attempt':0})
                else:
                    events=compact(feed,payload.get('data'),symbol,start,end)
                    put(key,{'status':'ok','events':events,'coverage_windows':[window],
                             'source':'FinMind / '+feed,'as_of':end,'next_attempt':0})
                refreshed+=1
            except Exception as exc:
                failed+=1
                failure_details.append({'error_code':describe(exc,'除權息事件')['error_code']})
                # Retain the old verified interval, but never extend it after failure.
                put(key,{**old,'next_attempt':now+3600,'last_failure':type(exc).__name__})
                if getattr(exc,'status',None) in (401,403,429):
                    put('annual:source:finmind',{'next_attempt':now+86400})
                    stop_reason='source_cooldown';break
        # Stale feeds not refreshed in this run, plus feeds not reached at all.
        pending=stale-refreshed+(len(tasks)-checked)
        result={'state':'partial' if failed else 'finished','action_requests':count,'failed_feeds':failed,
                'failure_details':failure_details,'skipped_fresh':skipped_fresh,'pending_feeds':pending,
                'symbols':len(ordered),'stop_reason':stop_reason}
        if market_symbol and all(covers(feed_state(get,market_symbol,f).get('coverage_windows',[]),start,end) for f in FEEDS):
            put('corporate:market_cursor',{'value':(market_cursor+1)%len(universe)})
        put('jobs:corporate_actions',result)
        return result


if __name__ == '__main__':print(run())
