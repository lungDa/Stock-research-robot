"""Bounded, resumable annual-data worker. No network calls from ratings/UI.
At most eight HTTP requests / ~60 seconds per run; 1 MiB per response.
"""
import os, re, time
from datetime import datetime, timezone,timedelta
from app.db import init_db, get, get_many, put, put_many
from app.providers.bounded_http import fetch_json
from app.providers.annual_free import (FINMIND, SEC, TW_DATASETS, SEC_CONCEPTS,
                                      taiwan_rows, taiwan_fund_profile, sec_records, us_rows,TW_CASH_SCHEMA)
from app.providers.market import normalize
from app.services.accounts import member_users
from app.services.watchlist import watched_symbols
from app.services.freshness import local_now
from app.providers.trailing import sec_period_records,us_trailing,taiwan_trailing,taiwan_eps_four_quarters
from app.services.finmind_budget import DAILY as FINMIND_DAILY
PERIOD_SCHEMA=1
TW_EPS_SCHEMA=1


# Only FinMind's structurally valid empty array (status 200, data == []).
# SEC empties stay contract failures: sec_records() cannot tell a missing
# concept from a malformed payload.
NO_DATA_ERRORS={'No source data; retain old snapshot'}

def compact(dataset, records, code):
    # Persist only needed columns; do not cache the full financial statements.
    if not isinstance(records,list): raise ValueError('Invalid data array')
    tags={'EPS','Revenue','IncomeAfterTaxes','Equity','CashFlowsFromOperatingActivities','PropertyAndPlantAndEquipment'}
    cols={'date','stock_id','type','value','origin_name','year','CashDividendPaymentDate',
          'CashExDividendTradingDate','CashEarningsDistribution','CashStatutorySurplus','close',
          'StockExDividendTradingDate','StockEarningsDistribution','StockStatutorySurplus'}
    result=[]
    for r in records:
        if not isinstance(r,dict) or str(r.get('stock_id'))!=code:continue
        if dataset in TW_DATASETS[:3] and r.get('type') not in tags:
            # Keep dividend cash-flow labels before parsing; preserve diagnostics
            # instead of losing every unfamiliar source label at compaction.
            if dataset!=TW_DATASETS[2]:continue
        result.append({k:v for k,v in r.items() if k in cols})
    return result


def run(symbols=None,max_requests=8,seconds=48,query=False):
    from app.db import leased
    init_db()
    # Must outlive the scheduled subprocess's 65s kill window; preparation
    # precedes the network budget and may itself take several DB round trips.
    with leased('annual:worker',180) as owned:
        if not owned:return {'state':'busy','annual_requests':0,'updated_symbols':0,'failed_feeds':0}
        result=_run(symbols,max_requests,seconds,query)
        if not query:
            put('jobs:annual',{'updated_at':datetime.now(timezone.utc).isoformat(),**(result or {})})
        return result


def _collect_symbols(symbols, now):
    """Explicit symbols, or watches + ANNUAL_SYMBOLS + requests + optional market batch."""
    explicit=symbols is not None
    symbols=([normalize(s) for s in symbols] if explicit else list(dict.fromkeys(normalize(s) for s in watched_symbols(member_users()))))
    # Optional operator-selected symbols allow bootstrapping before adding watches.
    for s in ([] if explicit else os.getenv('ANNUAL_SYMBOLS','').split(',')):
        if s.strip():
            s=normalize(s)
            if s not in symbols:symbols.append(s)
    if not explicit:
        from app.services.data_queue import requested
        for s in requested():
            if s not in symbols:symbols.append(s)
    if not explicit and os.getenv('ANNUAL_UNIVERSE_BATCH','').strip() == '1':
        # Cover the whole TWSE/TPEx universe gradually without loading every
        # company/feed pair into one invocation or blocking personal requests.
        from app.providers.universe import load as load_universe
        from app.services.market_coverage import verified_market_symbols
        try:
            universe=verified_market_symbols(get,now,get_many)
            if not universe and os.getenv('ANNUAL_REQUIRE_VERIFIED_MARKET')!='1':
                universe=sorted(set(s for s in load_universe() if s.endswith(('.TW','.TWO'))))
        except Exception:
            universe=[]
        if universe:
            start=int(get('annual:universe_cursor',{'value':0}).get('value',0))%len(universe)
            # Half the market batch follows the partial-coverage priority
            # snapshot; the other half remains a full-market round robin.
            # This avoids starving stocks absent from the diagnostic snapshot.
            from app.services.annual_priority import choose_market_batch
            snapshot=get('v27:priority:six_factor_provisional',{})
            if snapshot.get('scope') != 'SIX_FACTOR_PROVISIONAL':
                snapshot=get('v26:priority:partial',{})
            batch, advanced=choose_market_batch(universe,start,snapshot,now=now)
            put('annual:universe_cursor',{'value':(start+advanced)%len(universe)})
            for s in batch:
                if s not in symbols:
                    symbols.append(s)
    return symbols


def _eligible_symbols(symbols):
    """Drop ETF/fund and non 4-digit Taiwan codes; return (sorted symbols, quotes)."""
    # FinMind company financial statements are not applicable to ETF/fund
    # securities or alphanumeric exchange codes. Keep ordinary 4-digit shares.
    quotes={}
    for offset in range(0,len(symbols),80):
        quotes.update(get_many(['quote:'+s for s in symbols[offset:offset+80]]))
    def eligible(symbol):
        if not symbol.endswith(('.TW', '.TWO')):
            return True
        code = symbol.split('.')[0]
        if not re.fullmatch(r'\d{4}', code):
            return False
        quote = quotes.get('quote:' + symbol, {})
        if quote.get('kind') in ('ETF', 'ETN', 'FUND'):
            return False
        return True
    symbols = [symbol for symbol in symbols if eligible(symbol)]
    return sorted(symbols), quotes


def _build_tasks(symbols, quotes, token, sec_agent):
    # Cursor across symbol/feed pairs prevents one slow company starving others.
    tasks=[]
    for s in symbols:
        if s.endswith(('.TW','.TWO')) and token:
            tasks.extend((s,d) for d in TW_DATASETS)
        elif '.' not in s and sec_agent:
            quote=quotes.get('quote:'+s,{})
            if quote.get('kind')!='ETF':tasks.extend((s,m) for m in SEC_CONCEPTS)
    return tasks


def _run(symbols=None,max_requests=8,seconds=48,query=False):
    started=time.monotonic(); now=time.time(); today=local_now().date()
    token=os.getenv('FINMIND_TOKEN','').strip()
    sec_agent=os.getenv('SEC_USER_AGENT','').strip()
    if sec_agent and not re.search(r'[^\s@]+@[^\s@]+\.[^\s@]+',sec_agent):
        print('年度資料：SEC_USER_AGENT須包含維護者聯絡Email；本次不請求SEC。')
        sec_agent=''
    max_requests=max(1,min(int(max_requests),8));seconds=max(1,min(float(seconds),48))
    symbols=_collect_symbols(symbols, now)
    if not symbols:
        print('年度資料：尚無追蹤清單或可用市場母體，略過。')
        return {'state':'partial','reason':'no_symbols','annual_requests':0,'updated_symbols':0,'failed_feeds':0}
    symbols, quotes=_eligible_symbols(symbols)
    if not symbols:
        return {'annual_requests': 0, 'updated_symbols': 0, 'failed_feeds': 0, 'state': 'no_eligible_symbols'}
    tasks=_build_tasks(symbols, quotes, token, sec_agent)
    if not tasks:
        tw_count=sum(s.endswith(('.TW','.TWO')) for s in symbols)
        us_count=sum('.' not in s for s in symbols)
        reason=('missing_finmind_token' if tw_count and not token else
                'missing_sec_user_agent' if us_count and not sec_agent else
                'no_supported_source_tasks')
        print('年度資料未建立查詢任務：'+reason+'；不輸出憑證內容。')
        return {'state':'partial','reason':reason,'annual_requests':0,
                'updated_symbols':0,'failed_feeds':0,
                'eligible_tw_symbols':tw_count,'eligible_us_symbols':us_count,
                'finmind_configured':bool(token),'sec_configured':bool(sec_agent)}
    # Round-robin across companies, then feeds; retain the persisted cursor.
    tasks=sorted(tasks,key=lambda pair:((list(TW_DATASETS).index(pair[1]) if pair[1] in TW_DATASETS else list(SEC_CONCEPTS).index(pair[1])),pair[0]))
    # Network time budget starts after market/watchlist discovery and task construction.
    # Otherwise slow database reads can consume the entire budget before the first HTTP request.
    started=time.monotonic()
    count=0; touched=set(); failures=0; failure_codes=[]
    skipped_source_cooldown=0; skipped_feed_cooldown=0; skipped_budget=0
    def download(url,params=None,headers=None):
        nonlocal count, skipped_budget
        if count>=max_requests or time.monotonic()-started>=seconds:raise StopIteration
        from app.services.data_queue import source_slot
        source='finmind' if url==FINMIND else 'sec'
        if not source_slot(source,FINMIND_DAILY if source=='finmind' else 60):
            skipped_budget+=1
            raise StopIteration
        if time.monotonic()-started>=seconds:raise StopIteration
        count+=1
        return fetch_json(url,params,headers=headers,max_bytes=1048576,seconds=6)
    cursor_key='annual:query_cursor:'+symbols[0] if query else 'annual:cursor'
    cursor=get(cursor_key,{'value':0})['value']%len(tasks)
    scanned=0
    next_cursor=cursor
    source_states=get_many(['annual:source:finmind','annual:source:sec'])
    feed_states={}
    # Fetch only a bounded, rotating window of documents when needed. Avoid
    # individual Neon round trips and repeated writes for cooling tasks.
    for offset in range(len(tasks)):
        if count>=max_requests or time.monotonic()-started>=seconds:break
        i=(cursor+offset)%len(tasks); symbol,feed=tasks[i]
        scanned+=1
        source='finmind' if symbol.endswith(('.TW','.TWO')) else 'sec'
        next_cursor=(i+1)%len(tasks)
        if now<source_states.get('annual:source:'+source,{}).get('next_attempt',0):
            skipped_source_cooldown+=1
            continue
        if offset % 20 == 0 or 'annual:feed:'+symbol+':'+feed not in feed_states:
            window=[tasks[(cursor+j)%len(tasks)] for j in range(offset,min(offset+20,len(tasks)))]
            feed_states=get_many(['annual:feed:'+s+':'+f for s,f in window])
            # Missing documents are valid new tasks, not reasons to fetch again.
            for s,f in window:feed_states.setdefault('annual:feed:'+s+':'+f,{})
        statekey='annual:feed:'+symbol+':'+feed; state=feed_states.get(statekey,{})
        eps_migration=source=='finmind' and feed==TW_DATASETS[0] and state.get('eps_schema',0)<TW_EPS_SCHEMA
        migration=eps_migration or (feed==TW_DATASETS[2] and state.get('schema',0)<TW_CASH_SCHEMA) or ((feed==TW_DATASETS[3] or (source=='sec' and feed in ('eps','net_income','equity'))) and state.get('period_schema',0)<PERIOD_SCHEMA)
        if now<state.get('next_attempt',0) and not migration:
            skipped_feed_cooldown+=1
            continue
        if eps_migration:
            # Old versions discarded EPS. Refill recent quarters first without
            # erasing older financial rows or requesting eleven years again.
            start=today-timedelta(days=730)
            rest=[]
            for window in state.get('pending_windows',[]):
                if window['start']<str(start):rest.append({'start':window['start'],'end':min(window['end'],str(start-timedelta(days=1)))})
            if not state.get('records') and not rest:
                rest=[{'start':f'{today.year-11}-01-01','end':str(start-timedelta(days=1))}]
            state={**state,'pending_windows':[{'start':str(start),'end':str(today)}]+rest,'eps_schema':TW_EPS_SCHEMA,'next_attempt':0}
        # A slow database read must not reserve a feed we cannot actually try.
        if time.monotonic()-started>=seconds:
            next_cursor=i
            break
        # Reserve before request, including failures/interruption; no immediate retries.
        put_many({statekey:{**state,'next_attempt':now+86400,'schema':TW_CASH_SCHEMA,'period_schema':PERIOD_SCHEMA},
                  cursor_key:{'value':next_cursor}})
        try:
            period_records=[]
            if symbol.endswith(('.TW','.TWO')):
                from app.providers.finmind_batch import batch
                result,changed=batch(symbol,feed,state,today,download,compact,token)
                result.update(schema=TW_CASH_SCHEMA,period_schema=PERIOD_SCHEMA)
                if changed:
                    publish(symbol,statekey,result,today)
                    touched.add(symbol)
                else:
                    put(statekey,result)
                continue
            else:
                # SEC contact goes only to SEC. No token or identity is printed.
                index=get('annual:sec_tickers',{})
                if not index or now-index.get('at',0)>7*86400:
                    if now<get('annual:sec_index_retry',{}).get('at',0):
                        put(statekey,state)
                        skipped_source_cooldown+=1
                        continue
                    put('annual:sec_index_retry',{'at':now+86400})
                    raw=download('https://www.sec.gov/files/company_tickers.json',headers={'User-Agent':sec_agent})
                    mapping={str(r['ticker']).upper().replace('-','.'):str(r['cik_str']).zfill(10)
                             for r in raw.values() if isinstance(r,dict) and 'ticker' in r and 'cik_str' in r}
                    if not mapping:raise ValueError('Empty SEC ticker index')
                    index={'at':now,'mapping':mapping};put('annual:sec_tickers',index)
                cik=index['mapping'].get(symbol.replace('-','.'))
                if not cik:raise ValueError('SEC CIK not available')
                tag,unit=SEC_CONCEPTS[feed]
                payload=download(f'{SEC}CIK{cik}/us-gaap/{tag}.json',headers={'User-Agent':sec_agent})
                if str(payload.get('cik','')).zfill(10)!=cik:raise ValueError('SEC CIK mismatch')
                records=sec_records(payload,feed,today)
                if feed in ('eps','net_income','equity'):period_records=sec_period_records(payload,feed,unit,today)
                put('annual:cik:'+symbol,{'cik':cik})
            if not records:raise ValueError('No usable annual records; keep old snapshot')
            publish(symbol,statekey,{'next_attempt':now+7*86400,'records':records,'at':now,'status':'ok','schema':TW_CASH_SCHEMA,
                'period_schema':PERIOD_SCHEMA,'period_records':period_records},today)
            if feed==TW_DATASETS[2]:
                print({'symbol':symbol,'cash_dividend_labels':sorted({str(r.get('origin_name','')) for r in records if '股利' in str(r.get('origin_name','')) or '股息' in str(r.get('origin_name',''))})[:20]})
            touched.add(symbol)
        except StopIteration:
            next_cursor=i
            put_many({statekey:state,cursor_key:{'value':i}})
            break
        except Exception as exc:
            failures+=1
            from app.providers.source_errors import describe
            # A valid FinMind response with no rows (new listing, ETF)
            # is a data gap, not a format failure; it still shows as a warning.
            failure_codes.append('no_data' if str(exc) in NO_DATA_ERRORS else describe(exc,'年度資料')['error_code'])
            code=getattr(exc,'status',None) or getattr(getattr(exc,'response',None),'status_code',None)
            if code in (401,403,429):
                source_states['annual:source:'+source]={'next_attempt':now+86400}
                put('annual:source:'+source,source_states['annual:source:'+source])
            from app.providers.bounded_http import ResourceLimitError
            reason=('來源回應超過本批大小或時間預算' if isinstance(exc,ResourceLimitError) else
                    '來源拒絕或限流，等待冷卻' if code in (401,403,429) else
                    '來源未提供可用紀錄、連線失敗或格式未通過核對')
            put(statekey,{**state,'next_attempt':now+86400,'status':'failed','last_error':reason,
                          'last_attempt':now,'schema':TW_CASH_SCHEMA,'period_schema':PERIOD_SCHEMA})
            # No exception strings: remote URLs or headers must not expose tokens.
            print('年度資料來源未完成：'+symbol+' / '+feed+'；保留舊快取並冷卻一天。')
    if next_cursor!=cursor or scanned:put(cursor_key,{'value':next_cursor})
    summary={'annual_requests':count,'updated_symbols':len(touched),'failed_feeds':failures,
        'failure_details':[{'error_code':c} for c in failure_codes[:20]],
        'skipped_source_cooldown':skipped_source_cooldown,
        'skipped_feed_cooldown':skipped_feed_cooldown,
        'skipped_budget':skipped_budget,'scanned_tasks':scanned,'total_tasks':len(tasks),
        'state':('partial' if failures or (count==0 and (skipped_source_cooldown or skipped_feed_cooldown or skipped_budget)) else 'finished')}
    if count==0:
        summary['reason']=('source_cooldown' if skipped_source_cooldown else
            'feed_cooldown' if skipped_feed_cooldown else
            'daily_request_budget' if skipped_budget else 'no_due_tasks')
    print(summary)
    return summary


def publish(symbol,statekey,state,today):
    """Commit each successful feed and its derived snapshot together.

    A later timeout cannot leave a fresh feed hidden behind a stale annual
    snapshot for the full seven-day cooldown.
    """
    tw=symbol.endswith(('.TW','.TWO'))
    keys=['annual:feed:'+symbol+':'+f for f in (TW_DATASETS if tw else SEC_CONCEPTS)]
    documents=get_many(keys+([] if tw else ['annual:cik:'+symbol]))
    documents[statekey]=state
    feed_states={f:documents.get('annual:feed:'+symbol+':'+f,{}) for f in (TW_DATASETS if tw else SEC_CONCEPTS)}
    coverage={f:v['coverage_windows'] for f,v in feed_states.items() if 'coverage_windows' in v} if tw else {}
    feeds={f:v.get('records',[] if tw else {}) for f,v in feed_states.items()}
    rows=taiwan_rows(symbol,feeds,today,coverage) if tw else us_rows(documents['annual:cik:'+symbol]['cik'],feeds,today)
    profile=taiwan_fund_profile(symbol,feeds.get(TW_DATASETS[3],[]),today) if tw else {}
    if profile:
        profile['fetched_at']=feed_states[TW_DATASETS[3]].get('at',0)
        if TW_DATASETS[3] in coverage:profile['coverage_windows']=coverage[TW_DATASETS[3]]
    if tw:
        trailing=taiwan_trailing(symbol,feeds,today)
        quarterly=taiwan_eps_four_quarters(symbol,feeds.get(TW_DATASETS[0],[]),today)
        if quarterly:trailing['eps_four_quarter_sum']=quarterly
    else:
        trailing=us_trailing({m:feed_states[m].get('period_records',[]) for m in ('eps','net_income','equity')},today)
    put_many({statekey:state,'annual:shared:'+symbol:{'rows':rows,'updated_at':datetime.now(timezone.utc).isoformat(),
        'trailing':trailing,'fund_profile':profile,'status':'partial',
        'notes':['分批補齊；無資料不補零。美股EPS以USD/股計，台股以TWD/股計。',
                 'ETF不套用公司EPS與ROE；費用率與完整配息仍須可核對來源。']}})


if __name__=='__main__':run()
