"""全市場個人規則排名；共用快取，不改寫個人門檻。"""
import copy,math,time
from datetime import date,timedelta
from app.db import get,put,get_many
from app.services.multifactor import annual_rows,evaluate,settings_for,METRICS,config_hash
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

def collect(symbols,snapshots,target,user,deadline):
    from app.providers.taiwan_official import build_result
    from app.services.market_coverage import registry,cached_target_price,positive
    items=[];stats={'universe':len(symbols),'stock_quotes':0,'unknown_or_etf':0,'missing_price':0}
    base_keys = ('fundamentals:index:TW', 'fundamentals:index:TWO','official:catalog:TW','official:catalog:TWO')
    base = {**dict.fromkeys(base_keys, {}), **get_many(base_keys)}
    catalogs={market:registry(base['official:catalog:'+market],market) for market in ('TW','TWO')}
    stats.update(snapshot_quotes=0,backup_quotes=0,registry_classified=0,missing_price_symbols=[])
    from app.providers.corporate_actions import FEEDS,attach as adjust_technicals
    batch_size = 80 // (7 + len(FEEDS))
    for offset in range(0,len(symbols),batch_size):
        if time.monotonic()>deadline:raise TimeoutError('全市場排名超過時間預算；不發送不完整批次')
        batch=symbols[offset:offset+batch_size];keys=[]
        for s in batch:keys+=['quote:'+s,'twdaily:quote:'+s,'annual:shared:'+s,'annual:'+user+':'+s,'eps:official:'+s,'financial:official:'+s,'cashflow:official:'+s]
        keys+=['corporate:feed:'+s+':'+feed for s in batch for feed in FEEDS]
        docs={**base,**get_many(keys)}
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
    return items,stats

def messages(report):
    stats=report['coverage'];round_=report['round'];items=report['items']
    summary=(f"股海燈塔｜個人規則排名 {report['slot_label']}\n行情日 {report['target_date']}（收盤，非即時）\n母體 {stats['universe']}檔｜個股行情 {stats['stock_quotes']}檔\n必要資料足夠 {report['eligible']}檔｜符合 {report['matched']}檔｜列出 {len(items)}檔\n"+('母體來源部分涵蓋；' if report['universe_partial'] else '')+'資料缺漏者不算符合；排名限目前可評估範圍。\n'+(f'原條件零檔符合，逐輪放寬至第{round_}輪（每輪約10%）；找到符合即停止放寬，最多列10檔。\n' if round_ else '採原始個人規則；有符合即列實際數量，最多10檔，不為補足名額放寬。\n'))
    missing = report.get('missing_markets', [])
    if missing:
        summary+='未涵蓋市場：'+'、'.join({'TW':'上市','TWO':'上櫃'}[m] for m in missing if m in ('TW','TWO'))+'（缺當日行情，非全市場排名）。\n'
    if not items:summary+='目前無可推薦個股，不以缺資料或未達標股票湊數。\n'
    summary+='本次門檻（期間不變）：\n'+'\n'.join(f"{METRICS[r['metric']]} {r['op']} {r['threshold']:g}（{r['years']}年，{'必要' if r['required'] else '加分'}）" for r in report['rules'] if r['enabled'])
    summary+='\n同分依資料完整度、股票代號排序。規則篩選非報酬預測。'
    result=[summary]
    for i,d in enumerate(items,1):
        r=d['rating'];missing=[x['label'] for x in r['checks'] if x['passed'] is None]
        result.append(f"第{i}名｜{d['name']}（{d['symbol']}）\n{r['grade']}｜分數 {r['score']}｜完整度 {r['coverage']}%\n收盤日 {d['date']}｜TWD {d['price']:.2f}\n"+(f'採第{d["relaxation_round"]}輪放寬條件。\n' if d['relaxation_round'] else '符合原始規則。\n')+('加分項缺漏：'+'、'.join(missing)+'\n' if missing else '')+'依個人多因子規則篩選，非報酬保證。')
    if any(len(m)>4900 for m in result):raise ValueError('排名訊息過長，停止發送')
    return result

