"""全市場個人規則排名；共用快取，不改寫個人門檻。"""
import copy,math,time
from datetime import date,timedelta
from app.db import get,put,get_many
from app.services.multifactor import annual_rows,evaluate,settings_for,config_hash
from app.services.freshness import local_now
from app.services.trading_calendar import calendar_snapshot

def preferences(user):return get('recommendations:preferences:'+user,{'enabled':False})
def enable(user,enabled):
    if type(enabled) is not bool:raise ValueError('enabled須為布林值')
    put('recommendations:preferences:'+user,{'enabled':enabled});return preferences(user)

def calendar(year):
    from app.providers.exchange_calendar import load,URL
    from app.services.trading_calendar import valid_calendar
    key='recommendations:calendar:'+str(year);old=get(key,{})
    at=old.get('at') if isinstance(old,dict) else None
    age=time.time()-at if type(at) in (int,float) else -1
    if (valid_calendar(old,year) and len(old['closed'])>=5 and old['opened']
            and old.get('source')==URL and old.get('source_date')==f'{year}0101'
            and 0<=age<6*3600):return old
    result={**load(year),'at':time.time()}
    put(key,result);return result

def is_session(day):
    from app.services.trading_calendar import session
    overrides=get('recommendations:session_overrides',{})
    key='recommendations:calendar:'+str(day.year)
    row=calendar(day.year) if day.isoformat() not in overrides else None
    state=session(day,lambda k,d=None:row if k==key else get(k,d))
    if state is None:raise RuntimeError('缺少可核對的交易日曆，停止推播')
    return state

def target_day(today,slot):
    if slot=='evening':return today
    day=today-timedelta(days=1)
    for _ in range(20):
        if is_session(day):return day
        day-=timedelta(days=1)
    raise RuntimeError('無法確認前一交易日')

def relaxed(config,round_):
    c=copy.deepcopy(config);factor=.9**round_
    for r in c['stock_rules']:
        if not r['enabled'] or r['metric'] in ('fcf_positive','fcf_coverage') or r['op']=='==':continue
        v=r['threshold']
        if r['op'] in ('>','>='):v=v*factor if v>=0 else v/factor
        else:v=v/factor if v>=0 else v*factor
        if r['metric']=='dividend_streak':v=math.ceil(v)
        r['threshold']=round(v,6)
    return c

@calendar_snapshot
def rank(items,config,today):
    """Relax only an empty result; stop at the first tier with any matches."""
    chosen = {}
    eligible = 0
    last_round = 0
    last_rules = config['stock_rules']
    for round_ in range(4):
        c = relaxed(config, round_)
        last_rules = c['stock_rules']
        last_round = round_
        for data, rows in items:
            symbol = data['symbol']
            if symbol in chosen or data.get('kind') != 'STOCK':
                continue
            r = evaluate(data, c, rows, today=today)
            required = [x for x in r['checks'] if x['required']]
            if round_ == 0 and required and all(x['passed'] is not None for x in required):
                eligible += 1
            if r['grade'] not in ('買', '強力買'):
                continue
            if any(x['passed'] is not True for x in required):
                continue
            chosen[symbol] = {**data, 'rating': r, 'relaxation_round': round_}
        if chosen:
            break
    ranked = sorted(chosen.values(), key=lambda d: (
        d['relaxation_round'], -d['rating']['score'],
        -d['rating']['coverage'], d['symbol']))
    return {'items': ranked[:10], 'matched': len(chosen), 'round': last_round,
            'eligible': eligible, 'rules': last_rules,
            'original_config_hash': config_hash(config)}

def missing_price_reason(snap,code,target,catalog):
    """(price reason, registry state) for a stock without a target close.

    Price: no_close_on_target (listed, no close that day), snapshot_other_date
    (the file listed it only under another date), snapshot_unavailable (no
    usable file), absent_from_snapshot. Registry: in_registry,
    not_in_registry, registry_unavailable (the catalog could not be read)."""
    diagnostics=(snap.get('_meta') or {}).get('diagnostics') or {}
    rows=any(k!='_meta' for k in snap)
    if code in set(diagnostics.get('no_close') or ()):reason='no_close_on_target'
    elif code in (diagnostics.get('other_dates') or {}):reason='snapshot_other_date'
    elif not rows:reason='snapshot_unavailable'
    else:reason='absent_from_snapshot'
    registry_state='registry_unavailable' if not catalog else 'in_registry' if code in catalog else 'not_in_registry'
    return reason,registry_state

COLLECT_READERS = 3  # Concurrent reads: the full-market pass is ~300 small round trips, so it is
                     # bound by database latency, not CPU. Stays below the engine's pool (3 + 2).


def _prefetched(batches,keys_for,deadline):
    """Yield (batch, documents) in order while the next COLLECT_READERS batches are read in the
    background. The deadline is checked before each batch, as before; on any exit the reads not yet
    started are cancelled."""
    from collections import deque
    from concurrent.futures import ThreadPoolExecutor
    if not batches:
        return
    if time.monotonic()>deadline:raise TimeoutError('全市場排名超過時間預算；不發送不完整批次')
    pool=ThreadPoolExecutor(max_workers=COLLECT_READERS)

    def read(batch):
        # Each read is bounded by what is left of the budget, so a stalled read cannot hold the
        # pass (or the cleanup that waits for it) past the deadline.
        return pool.submit(get_many,keys_for(batch),timeout_seconds=max(1.0,deadline-time.monotonic()))
    try:
        queue=deque();upcoming=iter(batches)
        for batch in upcoming:
            queue.append((batch,read(batch)))
            if len(queue)>=COLLECT_READERS:break
        while queue:
            if time.monotonic()>deadline:raise TimeoutError('全市場排名超過時間預算；不發送不完整批次')
            batch,future=queue.popleft()
            documents=future.result()
            following=next(upcoming,None)
            if following is not None:
                queue.append((following,read(following)))
            yield batch,documents
    finally:
        pool.shutdown(wait=True,cancel_futures=True)


def collect(symbols,snapshots,target,user,deadline):
    from app.providers.taiwan_official import build_result
    from app.services.market_coverage import registry,cached_target_price,positive
    items=[];stats={'universe':len(symbols),'stock_quotes':0,'unknown_or_etf':0,'missing_price':0}
    base_keys = ('fundamentals:index:TW', 'fundamentals:index:TWO','official:catalog:TW','official:catalog:TWO')
    base = {**dict.fromkeys(base_keys, {}), **get_many(base_keys)}
    catalogs={market:registry(base['official:catalog:'+market],market) for market in ('TW','TWO')}
    stats.update(snapshot_quotes=0,backup_quotes=0,registry_classified=0,missing_price_symbols=[],
                 # Fixed reason counts for each missing price (no symbols in the log).
                 missing_price_reasons={},missing_price_registry={})
    from app.providers.corporate_actions import SYMBOL_FEEDS,CATALOG_FEEDS,catalog_key,attach as adjust_technicals
    base.update({**{catalog_key(f):{} for f in CATALOG_FEEDS},**get_many([catalog_key(f) for f in CATALOG_FEEDS])})
    batch_size = 80 // (7 + len(SYMBOL_FEEDS))

    def keys_for(batch):
        keys=[]
        for s in batch:keys+=['quote:'+s,'twdaily:quote:'+s,'annual:shared:'+s,'annual:'+user+':'+s,'eps:official:'+s,'financial:official:'+s,'cashflow:official:'+s]
        return keys+['corporate:feed:'+s+':'+feed for s in batch for feed in SYMBOL_FEEDS]
    for batch,fetched in _prefetched([symbols[o:o+batch_size] for o in range(0,len(symbols),batch_size)],keys_for,deadline):
        docs={**base,**fetched}
        for s in batch:
            code,market=s.rsplit('.',1);meta=base['fundamentals:index:'+market].get(code,{})
            kind=meta.get('fields',{}).get('kind',{}).get('value');cached=docs.get('quote:'+s,{})
            if kind is None:kind=cached.get('kind')
            if kind in (None,'UNKNOWN') and code in catalogs[market] and code not in catalogs['TWO' if market=='TW' else 'TW']:
                kind='STOCK';stats['registry_classified']+=1
            if kind in (None,'UNKNOWN') and (docs.get('eps:official:'+s,{}).get('rows') or docs.get('financial:official:'+s,{}).get('rows')):kind='STOCK'
            if kind!='STOCK':stats['unknown_or_etf']+=1;continue
            current=snapshots.get(market,{}).get(code)
            if not current or current.get('date')!=str(target) or not positive(current.get('close')):
                current=cached_target_price(s,target,cached,docs.get('twdaily:quote:'+s,{}))
                if not current:
                    stats['missing_price']+=1
                    reason,registry_state=missing_price_reason(snapshots.get(market) or {},code,target,catalogs[market])
                    for name,value in (('missing_price_reasons',reason),('missing_price_registry',registry_state)):
                        counter=stats[name];counter[market+':'+value]=counter.get(market+':'+value,0)+1
                    if code in catalogs[market] and len(stats['missing_price_symbols'])<500:
                        stats['missing_price_symbols'].append(s)
                    continue
                stats['backup_quotes']+=1
            else:stats['snapshot_quotes']+=1
            d={'symbol':s,'name':meta.get('name') or catalogs[market].get(code,{}).get('name') or current.get('name') or code,'kind':'STOCK','currency':'TWD','price':current['close'],'adjusted_close':current['close'],'date':str(target),'ma20':None,'ma60':None,'data_status':'partial','price_basis':'未還原收盤價'}
            for old in [cached,docs.get('twdaily:quote:'+s,{})]:
                if old.get('technical_history_incomplete'):continue
                history=[{**r,'volume':r.get('volume')} for r in old.get('history',[]) if r.get('date','')<=str(target)]
                if history:
                    last=max(history,key=lambda r:r['date'])
                    if last['date']==str(target) and last['close']==current['close']:
                        rebuilt=build_result(s,history,d,[]);d.update({k:rebuilt[k] for k in ('ma20','ma60','history')});break
                if old.get('date')==str(target) and old.get('price')==current['close'] and old.get('data_status')!='stale':
                    d.update({k:old.get(k) for k in ('ma20','ma60')});break
            d=adjust_technicals(d,lambda k,default=None:docs.get(k,default))
            stats['stock_quotes']+=1;items.append((d,annual_rows(user,s,docs)))
            if docs.get('annual:'+user+':'+s):
                # Research archive only: this stock without the user's own imports.
                stats.setdefault('public_rows',{})[s]=annual_rows(user,s,{**docs,'annual:'+user+':'+s:{}})
    return items,stats

def messages(report):
    items = report['items']
    round_ = report['round']
    summary = [
        f"股海燈塔｜個人排名 {report['slot_label']}",
        f"收盤日 {report['target_date']}",
        f"可評估 {report['eligible']} 檔｜符合 {report['matched']} 檔｜列出 {len(items)} 檔",
    ]
    if round_:
        summary.append(f"放寬至第 {round_} 輪")
    missing_labels = {'TW': '上市', 'TWO': '上櫃'}
    missing = [missing_labels[m] for m in report.get('missing_markets', []) if m in missing_labels]
    if missing:
        summary.append('未涵蓋市場：' + '、'.join(missing))
    elif report['universe_partial']:
        summary.append('母體涵蓋不全')
    if not items:
        summary.append('目前無可推薦個股')
    result = ['\n'.join(summary)]
    for i, d in enumerate(items, 1):
        rating = d['rating']
        row = (f"第{i}名｜{d['name']}（{d['symbol']}）\n"
               f"{rating['grade']}｜分數 {rating['score']}｜完整度 {rating['coverage']}%\n"
               f"收盤日 {d['date']}｜TWD {d['price']:.2f}")
        if any(c['passed'] is None for c in rating['checks']):
            row += '\n部分加分資料缺漏'
        result.append(row)
    if any(len(m) > 4900 for m in result):
        raise ValueError('排名訊息過長，停止發送')
    return result
