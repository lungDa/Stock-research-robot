"""At most two short Taiwan daily requests, sharing the FinMind budget."""
import os,time,re
from datetime import timedelta
from app.db import init_db,get,get_many,put,put_many,leased
from app.providers.bounded_http import fetch_json
from app.providers.annual_free import FINMIND,TW_DATASETS
from app.providers.finmind_batch import SourceRejected
from app.providers.source_errors import describe
from app.providers.tw_daily import parse
from app.services.freshness import local_now
from app.services.data_queue import requested,source_slot
from app.services.accounts import member_users
from app.services.watchlist import watched_symbols
from app.services.finmind_budget import DAILY as FINMIND_DAILY


def run(symbols=None,max_requests=2):
    init_db();now=time.time();today=local_now().date();count=updated=failed=0
    token=os.getenv('FINMIND_TOKEN','').strip()
    if not token:return {'state':'not_configured','tw_price_requests':0}
    max_requests=max(1,min(int(max_requests),2))
    explicit=symbols is not None
    with leased('annual:worker',180) as owned:
        if not owned:return {'state':'busy','tw_price_requests':0}
        if symbols is None:
            symbols=list(requested())+watched_symbols(member_users())+os.getenv('ANNUAL_SYMBOLS','').split(',')
        from app.providers.market import normalize
        symbols=sorted({normalize(s) for s in symbols if s.strip()})
        symbols=[s for s in symbols if re.fullmatch(r'\d{4,6}[A-Z]?\.(TW|TWO)',s)]
        # Preserve an independent watchlist/request rotation. At most one
        # market-only gap per scheduled invocation, never an extra request.
        gap=None
        if not explicit and (max_requests>=2 or not symbols):
            gap=next_gap(symbols,now)
        if not symbols and not gap:return {'state':'idle','tw_price_requests':0}
        cursor=get('twdaily:cursor',{}).get('value',0)%len(symbols) if symbols else 0
        plan=[(symbols[(cursor+offset)%len(symbols)],(cursor+offset+1)%len(symbols))
              for offset in range(len(symbols))]
        # One personal slot first; a gap is selected next and may consume the
        # second slot. Cooling personal tasks must not block the gap.
        if gap:plan.insert(1 if plan else 0,(gap,None))
        gap_requests=0;failure_details=[]
        for symbol,next_cursor in plan:
            if count>=max_requests or now<get('annual:source:finmind',{}).get('next_attempt',0):break
            key='twdaily:state:'+symbol
            if next_cursor is not None:put('twdaily:cursor',{'value':next_cursor})
            if now<get(key,{}).get('next_attempt',0):continue
            if not source_slot('finmind',FINMIND_DAILY):break
            count+=1
            if next_cursor is None:gap_requests+=1
            # Reserve before HTTP. Failures retry in an hour, never per page poll.
            put(key,{'status':'running','next_attempt':now+3600})
            try:
                payload=fetch_json(FINMIND,{'dataset':TW_DATASETS[4],'data_id':symbol.split('.')[0],
                    'start_date':str(today-timedelta(days=160)),'end_date':str(today)},
                    headers={'Authorization':'Bearer '+token},max_bytes=262144,seconds=6)
                if not isinstance(payload,dict) or payload.get('status')!=200:raise SourceRejected(payload.get('status') if isinstance(payload,dict) else None)
                result=parse(symbol,payload.get('data',[]),today,now,get('quote:'+symbol,{}))
                put_many({
                    'twdaily:quote:' + symbol: result,
                    key: {'status': 'ok', 'date': result['date'], 'history_count': result['history_count'],
                          'next_attempt': now + 6 * 3600, 'last_success': now},
                })
                updated += 1
            except Exception as exc:
                failed+=1;status=getattr(exc,'status',None) or getattr(getattr(exc,'response',None),'status_code',None)
                if status in (401,403,429):put('annual:source:finmind',{'next_attempt':now+86400})
                detail=describe(exc,'台股備援日線')
                if isinstance(exc,SourceRejected) and not detail['error_code'].startswith('http_'):detail={'error_code':'source_rejected','stage':'台股備援日線','reason':'FinMind拒絕本次資料集請求'}
                failure_details.append({'error_code':detail['error_code']})
                put(key,{'status':'failed','next_attempt':now+3600,'last_attempt':now,**detail})
        return {'state':'partial' if failed else 'finished','tw_price_requests':count,'updated_symbols':updated,'failed_feeds':failed,'failure_details':failure_details,'market_gap_requests':gap_requests}


def next_gap(personal,now):
    from app.services.trading_calendar import expected_close
    from app.services.market_coverage import registry,cached_target_price
    target=expected_close(local_now(),get)
    if target is None:return None
    task=get('market:price_gaps:'+str(target),{})
    stamp=task.get('at')
    if (task.get('target_date')!=str(target) or type(stamp) not in (int,float)
            or not 0<=now-stamp<=36*3600 or not isinstance(task.get('symbols'),list)):
        return None
    catalogs={market:registry(get('official:catalog:'+market,{}),market,now) for market in ('TW','TWO')}
    candidates=list(dict.fromkeys(s for s in task['symbols'][:500]
        if isinstance(s,str) and re.fullmatch(r'\d{4}\.(TW|TWO)',s)
        and s not in personal and s.split('.')[0] in catalogs[s.split('.')[1]]))
    if not candidates:return None
    key='twdaily:gap_cursor:'+str(target)
    cursor=get(key,{}).get('value',0)%len(candidates)
    batch=[candidates[(cursor+i)%len(candidates)] for i in range(min(12,len(candidates)))]
    docs=get_many([prefix+s for s in batch for prefix in ('twdaily:state:','twdaily:quote:','quote:')])
    checked=0
    for symbol in batch:
        checked+=1
        if now<docs.get('twdaily:state:'+symbol,{}).get('next_attempt',0):continue
        if cached_target_price(symbol,target,docs.get('quote:'+symbol,{}),docs.get('twdaily:quote:'+symbol,{})):continue
        put(key,{'value':(cursor+checked)%len(candidates)})
        return symbol
    put(key,{'value':(cursor+checked)%len(candidates)})
    return None


if __name__=='__main__':print(run())
