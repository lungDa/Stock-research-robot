"""小流量台股母體；不下載ISIN巨型HTML或Nasdaq整包名單。"""
import csv
import os
import re
import time
from pathlib import Path
from app.db import init_db, get, put, put_many
from app.providers.taiwan_official import SourceCooldown, snapshot
from app.services import source_health
from app.services.finmind_budget import DAILY as FINMIND_DAILY


def finmind_backup():
    """One optional free master-list request; prefer the latest market per code."""
    token=os.getenv('FINMIND_TOKEN','').strip();now=time.time()
    if not token:return {}
    cached=get('universe:finmind',{})
    if now-cached.get('at',0)<7*86400 and cached.get('markets'):return cached['markets']
    if now<get('universe:finmind_retry',{}).get('next_attempt',0) or now<get('annual:source:finmind',{}).get('next_attempt',0):return {}
    from app.providers.bounded_http import fetch_json
    from app.providers.annual_free import FINMIND,valid_day
    from app.services.data_queue import source_slot
    from app.services.freshness import local_now
    if not source_slot('finmind',FINMIND_DAILY):return {}
    put('universe:finmind_retry',{'next_attempt':now+3600})
    try:
        payload=fetch_json(FINMIND,{'dataset':'TaiwanStockInfo'},headers={'Authorization':'Bearer '+token},max_bytes=1048576,seconds=8)
        if not isinstance(payload,dict) or payload.get('status')!=200:raise ValueError('Invalid stock master')
        rows=payload.get('data')
        if not isinstance(rows,list):raise ValueError('Invalid stock master')
        latest={};conflicts=set()
        for row in rows:
            if not isinstance(row,dict):continue
            code=str(row.get('stock_id',''));day=valid_day(row.get('date'))
            if not re.fullmatch(r'\d{4}|00\d{3,4}[A-Z]?',code) or not day or day>local_now().date():continue
            if code not in latest or str(day)>latest[code]['date']:
                latest[code]=row;conflicts.discard(code)
            elif str(day)==latest[code]['date'] and row.get('type')!=latest[code].get('type'):conflicts.add(code)
        markets={'TW':[],'TWO':[]}
        for code,row in latest.items():
            market={'twse':'TW','tpex':'TWO'}.get(row.get('type'))
            if not market or code in conflicts:continue
            markets[market].append({'symbol':code+'.'+market,'name':str(row.get('stock_name') or code)})
        if not all(markets.values()):raise ValueError('Incomplete stock master markets')
        put('universe:finmind',{'at':now,'markets':markets})
        return markets
    except Exception as exc:
        code=getattr(getattr(exc,'response',None),'status_code',None)
        if code in (401,403,429):put('annual:source:finmind',{'next_attempt':now+86400})
        return {}


SAMPLE = 20   # codes listed per difference; the rest are counted
CODE = re.compile(r'\d{4}|00\d{3,4}[A-Z]?')
STOCK = re.compile(r'[1-9]\d{3}')   # 00xx are funds, not companies
CHECK_KEY = 'universe:registry_check'


def registry_check(current, registries, baseline):
    """Reconcile the scan universe with the validated official company registries.

    current: {market: set(codes)} for the markets built this run. registries: {market:
    (validated registry data, its 'at')}. baseline: {market: codes} from the previous
    Taipei day. Public company codes only."""
    out = {}
    for market, mine in current.items():
        stocks = {c for c in mine if STOCK.fullmatch(c)}
        official, at = registries.get(market, ({}, None))
        entry = {'universe': len(mine), 'stocks': len(stocks), 'registry': len(official),
                 'registry_age_hours': round((time.time() - at) / 3600, 1) if type(at) in (int, float) else None}
        if official:
            extra, missing = sorted(stocks - set(official)), sorted(set(official) - mine)
            entry.update({'not_in_registry': len(extra), 'not_in_registry_codes': extra[:SAMPLE],
                          'missing_from_universe': len(missing), 'missing_codes': missing[:SAMPLE]})
        before = {c for c in (baseline or {}).get(market) or [] if isinstance(c, str) and CODE.fullmatch(c)}
        if before:
            added, removed = sorted(mine - before), sorted(before - mine)
            entry.update({'added': len(added), 'added_codes': added[:SAMPLE],
                          'removed': len(removed), 'removed_codes': removed[:SAMPLE]})
        out[market] = entry
    return out


def record_check(current, registries, stored, today):
    """(result, document): the baseline is the last snapshot of an earlier day, so reruns on
    the same day keep comparing with yesterday. A market not built this run keeps its codes."""
    stored = stored if isinstance(stored, dict) else {}
    if stored.get('date') == today:
        baseline = stored.get('baseline') or {}
    else:
        baseline = stored.get('symbols') or {}
    result = registry_check(current, registries, baseline)
    symbols = {**(stored.get('symbols') or {}), **{m: sorted(c) for m, c in current.items()}}
    return result, {'date': today, 'baseline': baseline, 'symbols': symbols, 'at': time.time(),
                    'markets': result}


def build():
    init_db()
    rows = []
    partial = False
    backup=None
    market_status={}
    registries={}
    from app.services.market_coverage import registry
    for market in ('TW', 'TWO'):
        record=get('official:catalog:'+market,{})
        official=registry(record,market)
        registries[market]=(official,record.get('at') if official else None)
        key = 'universe:small:' + market
        prior = get(key)
        ttl = 7 * 86400 if prior and prior.get('complete') else 3600
        if prior and time.time() - prior['at'] < ttl:
            part = prior
        else:
            try:
                quotes = snapshot(market, background=True)  # scheduled: TPEx may be slow to answer
                items = []
                for code, quote in quotes.items():
                    # 普通股票與00開頭基金候選；商品正式分類保留至分類模組。
                    if re.fullmatch(r'\d{4}', code) or re.fullmatch(r'00\d{3,4}[A-Z]?', code):
                        items.append({'symbol': code+'.'+market, 'name': quote['name']})
                if not items: raise RuntimeError('沒有可用台股候選')
                complete = quotes.get('_meta', {}).get('complete', True)
                # 新回應只有一部分時，保留較完整的舊清單，不把缺漏標的刪掉。
                if prior and prior.get('complete') and not complete:
                    part = prior
                else:
                    part = {'at':time.time(), 'rows':items, 'complete':complete}
                    put(key, part)
                source_health.record('universe:' + market, 'ok' if complete else 'partial')
            except Exception as exc:
                if prior:
                    part = prior
                    print(f'{market}母體更新暫不可用，使用舊清單：{type(exc).__name__}')
                    if not isinstance(exc, SourceCooldown):  # a cool-down repeats a failure already recorded
                        source_health.record('universe:' + market, 'stale_fallback', type(exc).__name__)
                else:
                    if not isinstance(exc, SourceCooldown):
                        source_health.record('universe:' + market, 'fail', type(exc).__name__)
                    if backup is None:backup=finmind_backup()
                    if backup.get(market):
                        part={'at':time.time(),'rows':backup[market],'complete':True,'source':'FinMind / TaiwanStockInfo'}
                        put(key,part)
                    elif official:
                        part={'at':time.time(),'rows':[{'symbol':code+'.'+market,'name':row['name']}
                              for code,row in official.items()],'complete':False,'source':'official_company_registry_only'}
                    else:
                        print(f'{market}母體暫不可用，本次不涵蓋該市場：{type(exc).__name__}')
                        partial = True
                        continue
        # An incomplete official snapshot may be supplemented by a verified
        # complete master list, but never labelled complete merely by count.
        if not part.get('complete',False):
            if backup is None:backup=finmind_backup()
            if backup.get(market):
                merged={row['symbol']:row for row in part['rows']}
                merged.update({row['symbol']:row for row in backup[market]})
                part={'at':time.time(),'rows':list(merged.values()),'complete':True,
                      'source':'official_partial_plus_FinMind_verified_master'}
                put(key,part)
        # A closing-price feed omits suspended/newly listed companies. A
        # current official registry adds their identity, not fictional prices.
        merged={row['symbol']:row for row in part['rows']}
        for code, company in official.items():
            merged.setdefault(code+'.'+market,{'symbol':code+'.'+market,'name':company['name']})
        part={**part,'rows':list(merged.values())}
        market_status[market]={'count':len(part['rows']),'complete':bool(part.get('complete')),
                               'source':part.get('source','official_snapshot')}
        rows.extend(part['rows'])
        partial |= not part.get('complete', False)
    if not rows:
        raise RuntimeError('兩個市場都沒有可用母體；停止掃描，不冒用示範清單')
    rows = list({row['symbol']:row for row in rows}.values())
    out = Path('data/universe.csv'); out.parent.mkdir(parents=True, exist_ok=True)
    temp = out.with_suffix('.tmp')
    with temp.open('w',encoding='utf-8',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=['symbol','name']);writer.writeheader();writer.writerows(rows)
    temp.replace(out)
    scope={'partial':partial, 'count':len(rows), 'market':'TW/TWO',
           'updated_at':time.time(),'markets':market_status}
    check=None
    import json
    try:   # Diagnostic only: never stops the scan.
        from app.services.freshness import local_now
        current={m:{r['symbol'].split('.')[0] for r in rows if r['symbol'].endswith('.'+m)} for m in market_status}
        check,document=record_check(current,registries,get(CHECK_KEY),str(local_now().date()))
        put_many({'universe:scope':scope,CHECK_KEY:document})
        print('UNIVERSE_CHECK '+json.dumps(check,ensure_ascii=False,sort_keys=True),flush=True)
    except Exception as exc:
        check=None
        put('universe:scope',scope)
        print('UNIVERSE_CHECK '+json.dumps({'error':type(exc).__name__}),flush=True)
    print(f'台股候選母體{len(rows)}檔；部分涵蓋={partial}；美股本階段不主動掃描')
    return {'state':'partial' if partial else 'finished','market_symbols':len(rows),'market_complete':not partial,
            'markets':market_status,'registry_check':check}

if __name__ == '__main__': build()
