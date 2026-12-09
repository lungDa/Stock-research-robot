"""最多兩次1MiB串流下載、30秒軟預算；失敗保留資料並繼續輪替。"""
import logging
import time

import requests
from app.db import init_db,get,put
from app.providers.bounded_http import fetch_json
from app.providers.fundamentals import FEEDS,OTC,merge
from app.providers.source_errors import describe


def run():
    from app.db import leased
    from datetime import datetime,timezone
    init_db()
    with leased('annual:worker',180) as owned:
        if not owned:return []
        result=_run()
        put('jobs:fundamentals',{'updated_at':datetime.now(timezone.utc).isoformat(),'feeds':result})
        return result


def _run():
    start=time.monotonic(); now=time.time()
    cursor=get('fundamentals:cursor',{'value':0})['value']%len(FEEDS)
    results=[]
    for offset in range(2):
        if time.monotonic()-start >= 20: break
        i=(cursor+offset)%len(FEEDS); market,category,url=FEEDS[i]
        key='fundamentals:feed:'+url
        state=get(key,{})
        status='cached'
        detail=None
        # The TPEx OpenAPI catalog documents a financial-information ('A')
        # endpoint for each income-statement sector. Use it on a subsequent
        # scheduled attempt after a contract failure, never to retry HTTP
        # denials/limits or increase the per-run request budget.
        alternative = url+'A' if market=='TWO' and category=='eps' and url in {
            OTC+'mopsfin_t187ap06_O_'+sector for sector in ('ci','basi','bd','fh','ins','mim')
        } else None
        source = alternative if alternative and state.get('source')==alternative else url
        if now>=state.get('next_attempt',0):
            # 先寫冷卻，途中中斷也不連續重打；一天最多一次同端點。
            put(key,{**state, 'next_attempt':now+86400})
            try:
                payload=fetch_json(source,max_bytes=1048576,seconds=6,array=True)
                count=merge(market,payload['records'],category,source,now)
                if not count: raise ValueError('沒有可解析的基本面資料')
                status=f"{count}筆；完整={payload['complete']}"
                put(key,{'next_attempt':now+86400,'updated_at':now,
                         'complete':payload['complete'],'count':count,
                         **({'source':source} if source!=url else {})})
            except Exception as exc:
                status='failed:'+type(exc).__name__
                detail=describe(exc,'共享基本面')
                response = getattr(exc, 'response', None)
                code = getattr(response, 'status_code', None)
                if isinstance(exc, (requests.Timeout, requests.ConnectionError)) or (
                    code is not None and 500 <= code < 600
                ):
                    put(key, {**state, 'next_attempt': now + 3600})
                elif alternative and detail['error_code']=='contract':
                    # Alternate between the documented endpoint and its 'A'
                    # variant; never stay on a failing alternative forever.
                    other=alternative if source==url else url
                    put(key,{**{k:v for k,v in state.items() if k!='source'},'next_attempt':now+86400,
                             **({'source':other} if other!=url else {})})
                logging.warning('基本面來源暫不可用，保留既有資料：%s %s',market,category)
        results.append({'market':market,'category':category,'status':status, **({'failure':detail} if detail else {})})
        put('fundamentals:cursor',{'value':(i+1)%len(FEEDS)})
    print(results)
    return results

if __name__=='__main__': run()
