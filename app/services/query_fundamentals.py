"""A small foreground batch, followed by a persistent scheduled queue.
No access to personal watches; querying does not subscribe or add a watch.
"""
import os,time,re
from app.db import get,put,claim,get_many
from app.services.stock_identity import canonical_symbol
from app.providers.annual_free import TW_DATASETS,SEC_CONCEPTS
from app.services.freshness import local_now


def read_feeds(symbol):
    feeds = TW_DATASETS if symbol.endswith(('.TW', '.TWO')) else SEC_CONCEPTS
    keys = {feed: f'annual:feed:{symbol}:{feed}' for feed in feeds}
    documents = get_many(keys.values())
    return {feed: documents.get(key, {}) for feed, key in keys.items()}


def feed_status(symbol, snapshot=None):
    snapshot = read_feeds(symbol) if snapshot is None else snapshot
    feeds, states = snapshot.keys(), snapshot.values()
    complete=sum(s.get('status')=='ok' and bool(s.get('records')) for s in states)
    return {'available_feeds':complete,'total_feeds':len(states),
            'feeds':[{'dataset':feed,'state':s.get('status','pending'),'reason':s.get('last_error',''),
                      'pending_windows':len(s.get('pending_windows',[])),'downloaded_records':len(s.get('records',[])),
                      'latest_record_date':max((str(r.get('date','')) for r in s.get('records',[]) if isinstance(r,dict) and re.fullmatch(r'\d{4}-\d{2}-\d{2}',str(r.get('date','')))),default=''),
                      'retry_after_seconds':max(0,round(s.get('next_attempt',0)-time.time()))}
                     for feed,s in zip(feeds,states)]}


def prepare(symbol):
    symbol=canonical_symbol(symbol);now=time.time()
    snapshot = read_feeds(symbol)
    status=feed_status(symbol, snapshot)
    base={'symbol':symbol,'annual_requests':0,'updated_symbols':0,'failed_feeds':0,**status}
    # No queueing until configured; never announce a download that did not start.
    tw=symbol.endswith(('.TW','.TWO'))
    if not (os.getenv('FINMIND_TOKEN','').strip() if tw else os.getenv('SEC_USER_AGENT','').strip()):
        return {**base,'state':'not_configured','message':'伺服器尚未設定'+('FINMIND_TOKEN' if tw else 'SEC_USER_AGENT')+'，本次未下載；可先顯示已有行情。'}
    if not tw and not re.search(r'[^\s@]+@[^\s@]+\.[^\s@]+',os.getenv('SEC_USER_AGENT','')):
        return {**base,'state':'not_configured','message':'SEC_USER_AGENT須包含維護者聯絡Email，本次未下載。'}
    if not tw and ('.' in symbol or get('quote:'+symbol,{}).get('kind')=='ETF'):
        return {**base,'state':'unsupported','message':'此標的未啟用個股財報下載，保留已有行情與資料。'}
    source='finmind' if tw else 'sec'
    if now<get('annual:source:'+source,{}).get('next_attempt',0):
        return {**base,'state':'cooldown','message':'資料來源冷卻中，本次未重試，先使用已有快取。'}
    last=get('annual:query_result:'+symbol,{})
    if now-last.get('at',0)<300:
        return {**base,'state':'cached','message':'此標的剛已處理，使用共用快取；未重複下載。'}
    if all(state.get('status') == 'ok' and now < state.get('next_attempt', 0)
           for state in snapshot.values()):
        return {**base,'state':'cached','message':'資料集已在共用快取有效期間內，本次未重複下載。'}
    # Shared cap applies to private and public callers alike: 2/minute, 30/day.
    from app.services.data_queue import enqueue
    if not enqueue(symbol):
        return {**base,'state':'limited','message':'待補清單暫滿，保留已有資料；請稍後重試。'}
    minute=str(int(now//60));day=str(local_now().date())
    if not any(claim('annual:query_minute:'+minute+':'+str(i),{'at':now}) for i in range(2)):
        return {**base,'state':'limited','queued_for_schedule':True,'message':'即時下載額度暫滿，已加入排程續補；先顯示已有資料。'}
    if not any(claim('annual:query_day:'+day+':'+str(i),{'at':now}) for i in range(30)):
        return {**base,'state':'limited','queued_for_schedule':True,'message':'今日即時下載額度已滿，已加入排程續補；先顯示已有資料。'}
    # Reserve before starting, so a timed out browser does not immediately repeat.
    put('annual:query_result:'+symbol,{'at':now,'state':'running'})
    try:
        from jobs.refresh_annual import run
        summary=run(symbols=[symbol],max_requests=2,seconds=12,query=True) or {}
        result={**base,**summary,**feed_status(symbol)}
        if result['failed_feeds']:
            state='partial' if result['updated_symbols'] else 'failed'
            msg='本批有下載失敗項目；保留成功資料與舊快取，待排程續補。'
        elif result['annual_requests']==0:
            state='cached';msg='沒有需要重新下載的資料集，使用快取或等待冷卻結束。'
        elif result['available_feeds']<result['total_feeds']:
            state='partial';msg='本批下載已結束，已取得部分資料；其餘已加入排程續補，不需加入追蹤。'
        else:
            state='updated';msg='本批更新已完成；來源有涵蓋的資料集已取得，個別欄位仍可能缺漏。'
        result.update(state=state,message=msg)
    except Exception:
        result={**base,'state':'failed','message':'本次下載未完成，保留已有資料，已加入排程續補。'}
    put('annual:query_result:'+symbol,{'at':now,**result})
    return result


def request_download(symbol):
    """Return immediately after a bounded durable enqueue, before any HTTP call."""
    from app.db import leased
    from app.services.data_queue import enqueue
    symbol=canonical_symbol(symbol);now=time.time()
    with leased('annual:enqueue_symbol:'+symbol,15) as owned:
        if not owned:return {**_status(symbol),'state':'queued','message':'此標的正在安排更新。'}
        old=get('annual:query_result:'+symbol,{})
        if now-old.get('at',0)<300:
            return {**_status(symbol),'state':old.get('state','cached'),
                    'message':old.get('message','此標的剛已處理，未重複下載。')}
        tw=symbol.endswith(('.TW','.TWO'))
        eps_supported=bool(re.fullmatch(r'\d{4}\.(TW|TWO)',symbol)) and get('quote:'+symbol,{}).get('kind')!='ETF'
        configured=bool(os.getenv('FINMIND_TOKEN','').strip()) if tw else bool(
            re.search(r'[^\s@]+@[^\s@]+\.[^\s@]+',os.getenv('SEC_USER_AGENT','')))
        if not tw and ('.' in symbol or get('quote:'+symbol,{}).get('kind')=='ETF'):
            return {**_status(symbol),'state':'unsupported','message':'此標的財報來源尚未支援，保留已有行情。'}
        if not configured and not eps_supported:
            return {**_status(symbol),'state':'not_configured','message':'伺服器尚未設定適用的資料來源，本次未下載。'}
        # Capacity controls immediate work, not durable replenishment requests.
        if not enqueue(symbol):return {**_status(symbol),'state':'limited','message':'待補清單暫滿，請稍後重試。'}
        minute=str(int(now//60));day=str(local_now().date())
        if not any(claim('annual:query_minute:'+minute+':'+str(i),{'at':now}) for i in range(2)) or not any(
            claim('annual:query_day:'+day+':'+str(i),{'at':now}) for i in range(30)):
            result={**_status(symbol),'at':now,'state':'limited','queued_for_schedule':True,'message':'即時下載額度暫滿；已加入排程續補，先保留已有資料。'}
            put('annual:query_result:'+symbol,result)
            return result
        result={**_status(symbol),'at':now,'state':'queued','message':'已安排背景補資料，可先查看行情；完成後會在此頁提醒。'}
        put('annual:query_result:'+symbol,result)
        return result


def process_download(symbol):
    """Best-effort immediate batch; scheduled workers recover after interruption."""
    from app.db import leased
    with leased('annual:query_process:'+symbol,240) as owned:
        if not owned:return
        started=time.time()
        put('annual:query_result:'+symbol,{'at':started,'state':'running','message':'背景正在補資料，可繼續操作。'})
        try:
            from jobs.refresh_eps import run as eps_run
            from jobs.refresh_annual import run
            from jobs.refresh_tw_financials import run as official_run
            from jobs.refresh_tw_prices import run as tw_prices
            from app.services.freshness import quote_due
            remaining=2;eps={'eps_requests':0};prices={'tw_price_requests':0}
            cash={'cash_requests':0}
            official_failed=get('mopsfin:feed:'+symbol+':eps',{}).get('status')=='failed' or time.time()<get('annual:source:mopsfin',{}).get('next_attempt',0)
            if official_failed and re.fullmatch(r'\d{4}\.TW',symbol):
                eps=eps_run([symbol]);remaining-=eps.get('eps_requests',0)
            if remaining and official_failed and symbol.endswith(('.TW','.TWO')) and quote_due(get('quote:'+symbol)):
                prices=tw_prices([symbol],max_requests=1);remaining-=prices.get('tw_price_requests',0)
            official=official_run([symbol],max_requests=remaining,seconds=12) if remaining and re.fullmatch(r'\d{4}\.(TW|TWO)',symbol) else {'official_requests':0}
            remaining-=official.get('official_requests',0)
            if remaining and not eps.get('eps_requests') and re.fullmatch(r'\d{4}\.TW',symbol):
                eps=eps_run([symbol]);remaining-=eps.get('eps_requests',0)
            if remaining and re.fullmatch(r'\d{4}\.(TW|TWO)',symbol) and get('cashflow:catalog',{}).get('metric'):
                from jobs.refresh_cash_dividends import run as cash_run
                cash=cash_run([symbol],max_requests=1);remaining-=cash.get('cash_requests',0)
            summary=(run([symbol],max_requests=remaining,seconds=12,query=True) or {}) if remaining else {}
            result={**summary,'eps_requests':eps.get('eps_requests',0),'official_requests':official.get('official_requests',0),'tw_price_requests':prices.get('tw_price_requests',0),'cash_requests':cash.get('cash_requests',0)}
            failed=summary.get('failed_feeds',0)>0 or eps.get('state')=='failed' or official.get('failed_feeds',0)>0 or prices.get('failed_feeds',0)>0 or cash.get('failed_feeds',0)>0
            coverage = feed_status(symbol)
            state='partial' if failed or coverage['available_feeds'] < coverage['total_feeds'] else 'updated'
            if summary.get('state')=='busy':state='partial'
            result.update(at=started,state=state,message='本批背景處理已結束；'+('仍有缺項，待排程續補，請查看各欄原因。' if state=='partial' else '請核對各欄期間與來源，資料集齊全不代表每個欄位都有值。'))
        except Exception:
            result={'at':started,'state':'failed','message':'本批未完成，已保留資料與待補清單，待排程續補。'}
        put('annual:query_result:'+symbol,result)


def status(symbol):
    return _status(canonical_symbol(symbol))


def _status(symbol):
    last=get('annual:query_result:'+symbol,{})
    if last.get('state') in ('running','queued') and time.time()-last.get('at',0)>300:
        last={**last,'state':'partial','message':'即時批次未確認完成；待補需求仍保留，由排程續補。'}
    return {'symbol':symbol,'annual_requests':0,'updated_symbols':0,'failed_feeds':0,
            'state':'idle','message':'尚未安排下載',**last,**feed_status(symbol),
            'eps_status':get('eps:state:'+symbol,{}),
            'history_status':get('history:state:'+symbol,{}),
            'tw_daily_status':get('twdaily:state:'+symbol,{}),
            'cash_dividend_status':cash_status(symbol) if symbol.endswith(('.TW','.TWO')) else {},
            'official_annual_status':{field:get('mopsfin:feed:'+symbol+':'+field,{}) for field in ('eps','roe_pct')},
            'official_annual_source':get('annual:source:mopsfin',{})}


def cash_status(symbol):
    from app.db import get_many
    years=list(range(local_now().date().year-1,local_now().date().year-6,-1))
    from app.services.bulk_dividends import verified_paid
    keys=['annual:shared:'+symbol,'cashflow:official:'+symbol,'cashflow:catalog_state','annual:source:mopsfin',
          'financial:official:'+symbol]+[f'cashflow:state:{symbol}:{year}' for year in years]
    docs=get_many(keys);shared=docs.get(keys[0],{}).get('rows',{});official=docs.get(keys[1],{}).get('rows',{})
    bulk=docs.get('financial:official:'+symbol,{}).get('rows',{})
    rows=[]
    for year in years:
        y=str(year);entry=shared.get(y,{})
        if entry.get('cash_dividends_paid') is None:entry=official.get(y,{})
        # Shared > mopsfin > MOPS XBRL archive (only a promoted, attributed value).
        if entry.get('cash_dividends_paid') is None and verified_paid(bulk.get(y),y) is not None:entry=bulk[y]
        state=docs.get(f'cashflow:state:{symbol}:{year}',{})
        value=entry.get('cash_dividends_paid')
        # A source-wide failure happens before individual company rows exist.
        # Surface it instead of leaving every stock indefinitely pending.
        if value is None and not state:
            for global_key in ('cashflow:catalog_state','annual:source:mopsfin'):
                blocker=docs.get(global_key,{})
                if blocker.get('reason') and blocker.get('next_attempt',0)>time.time():
                    state={**blocker,'status':'failed'};break
        rows.append({'year':year,'value':value,'state':'available' if value is not None else state.get('status','pending'),
            'reason':state.get('reason','') if value is None else entry.get('cash_dividends_paid_basis','已保存年度支出'),
            'retry_after_seconds':max(0,round(state.get('next_attempt',0)-time.time())) if value is None else 0,
            'source':entry.get('field_sources',{}).get('cash_dividends_paid',{}).get('url',entry.get('source_url',''))})
    return {'years':rows,'available_years':sum(row['value'] is not None for row in rows),'total_years':len(years)}
