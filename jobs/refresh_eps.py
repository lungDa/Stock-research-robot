"""One verified TWSE company profile per run; no inferred quarterly EPS."""
import os,time,re
from datetime import datetime,timezone
from app.db import init_db,get,get_many,put,leased
from app.services.data_queue import requested,source_slot
from app.services.accounts import member_users
from app.services.watchlist import watched_symbols
from app.services.freshness import local_now
from app.providers.market import normalize
from app.providers.twse_eps import fetch
from app.providers.source_errors import describe
from app.services.stock_identity import load_catalogs, resolve_stock
POLICY_VERSION=2


def transient(error_code):
    return error_code in ('timeout','connection','http_500','http_502','http_503','http_504')


def run(symbols=None):
    init_db();now=time.time()
    with leased('annual:worker',180) as owned:
        if not owned:return {'state':'busy','eps_requests':0}
        if symbols is None:
            symbols=list(requested())+watched_symbols(member_users())
            symbols+=[s.strip() for s in os.getenv('ANNUAL_SYMBOLS','').split(',') if s.strip()]
        catalogs=load_catalogs(get_many,now)
        symbols=sorted({resolve_stock(normalize(s),catalogs) for s in symbols if s.strip()})
        symbols=[s for s in symbols if re.fullmatch(r'\d{4}\.TW',s)]
        # Batched reads; keep only the symbols, not every full quote document.
        eligible=[]
        for offset in range(0,len(symbols),80):
            batch=symbols[offset:offset+80]
            quotes=get_many(['quote:'+s for s in batch])
            eligible+=[s for s in batch if quotes.get('quote:'+s,{}).get('kind')!='ETF']
        symbols=eligible
        if not symbols:return {'eps_requests':0}
        cursor=get('eps:cursor',{'value':0})['value']%len(symbols)
        for offset in range(len(symbols)):
            i=(cursor+offset)%len(symbols);symbol=symbols[i];key='eps:state:'+symbol
            old=get(key,{})
            # One-time migration: an old two-second timeout must not block the
            # new policy for an entire day. Never bypass rejection/format cooldowns.
            migrate=old.get('policy_version',0)<POLICY_VERSION and old.get('status')=='failed' and transient(old.get('error_code'))
            if now<old.get('next_attempt',0) and not migrate:continue
            if not source_slot('twse_eps',12):return {'state':'limited','eps_requests':0}
            put('eps:cursor',{'value':i+1})
            put(key,{**old,'next_attempt':now+300,'last_attempt':now,'policy_version':POLICY_VERSION})
            try:
                result=fetch(symbol,local_now().date())
                previous=get('eps:official:'+symbol,{})
                rows={**previous.get('rows',{}),**result['rows']}
                put('eps:official:'+symbol,{**result,'rows':rows,'updated_at':datetime.now(timezone.utc).isoformat()})
                put(key,{'status':'ok','next_attempt':now+7*86400,'last_success':now,
                         'report_date':result['report_date'],'years':sorted(rows),
                         'policy_version':POLICY_VERSION,'transient_failures':0})
                return {'state':'updated','eps_requests':1,'symbol':symbol}
            except Exception as exc:
                # Fixed error: never expose a remote response, user, or credential.
                detail=describe(exc,'TWSE年度EPS PDF')
                attempts=min(8,old.get('transient_failures',0)+1) if transient(detail['error_code']) else 0
                delay=min(300*3**(attempts-1),3*3600) if attempts else 86400
                put(key,{**old,'status':'failed','last_attempt':now,'next_attempt':now+delay,
                         'policy_version':POLICY_VERSION,'transient_failures':attempts,**detail})
                return {'state':'failed','eps_requests':1,'symbol':symbol,'error_code':detail['error_code']}
        return {'state':'cached','eps_requests':0}


if __name__=='__main__':print(run())
