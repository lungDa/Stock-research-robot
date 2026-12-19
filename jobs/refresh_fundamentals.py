"""最多兩次串流下載、40秒軟預算；失敗保留資料並繼續輪替，暫時性失敗一小時後優先補抓。"""
import logging
import threading
import time

import requests
from app.db import init_db,get,put
from app.providers.bounded_http import (RETRY_REASONS, TPEX_BACKGROUND_SECONDS, TPEX_BACKGROUND_TIMEOUT,
                                        NoRecordsError, ResourceLimitError, fetch_json, is_transient)
from app.providers.fundamentals import FEEDS,OTC,TW,is_empty_placeholder,merge
from app.providers.source_errors import describe
from app.services import source_health


def run():
    from app.db import leased
    from datetime import datetime,timezone
    init_db()
    with leased('annual:worker',180) as owned:
        if not owned:return []
        result=_run()
        put('jobs:fundamentals',{'updated_at':datetime.now(timezone.utc).isoformat(),'feeds':result})
        return result


LARGE_FEEDS = {OTC+'mopsfin_t187ap06_O_ci', TW+'opendata/t187ap06_L_ci',
               OTC+'mopsfin_t187ap29_C_O', TW+'opendata/t187ap29_C_L'}


def max_bytes(url):
    # General-industry EPS and ROE reports run 0.4-1.4 MB depending on the season (2026-12:
    # TWSE EPS 1.43 MB, ROE 1.23 MB); a 1 MiB cap silently dropped the last companies.
    return 3145728 if url in LARGE_FEEDS else 1048576


RUN_BUDGET = 40          # Soft budget; the daily step allows 60 s.
MAX_REQUESTS = 2
RETRY_AFTER = 3600       # Timeouts, dropped connections, 5xx, a cut stream.
LIMITED_AFTER = 7200     # HTTP 429.
DAY = 86400
MAX_ATTEMPTS = 3         # Per feed in a rolling 24 h, retries included.


def _budget(market, url=''):
    """(seconds, socket_timeout, seconds that must be left to start). TPEx needs the patient budget.

    fetch_json checks its time budget between chunks, so one request can take up to its budget
    plus one read timeout (20 + 15 s for TPEx). A request starts only if that worst case fits."""
    if market == 'TWO':
        return TPEX_BACKGROUND_SECONDS, TPEX_BACKGROUND_TIMEOUT, TPEX_BACKGROUND_SECONDS + TPEX_BACKGROUND_TIMEOUT[1]
    if url in LARGE_FEEDS:
        return 12, (3, 5), 17
    return 6, (2, 2), 10


def _hard_limit(call, seconds):
    """Run a download in a daemon thread and stop waiting after ``seconds``.

    A trickling stream can keep fetch_json between its time checks; this bounds the wait so the
    job finishes inside its step limit. The thread only downloads (no database), and the caller
    starts nothing else after an abandoned download."""
    box = {}

    def target():
        try:
            box['value'] = call()
        except BaseException as exc:  # re-raised below
            box['error'] = exc
    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        raise HardTimeout('下載超過時間上限')
    if 'error' in box:
        raise box['error']
    return box['value']


class HardTimeout(TimeoutError):
    pass


def _recent(state, now):
    return [t for t in state.get('attempts', []) if isinstance(t, (int, float)) and now - t < DAY]


def _next_after(state, now, wait):
    """Retry after ``wait`` unless the rolling 24 h attempt cap is used up."""
    recent = _recent(state, now)
    if len(recent) >= MAX_ATTEMPTS:
        return max(now + wait, min(recent) + DAY), False
    return now + wait, True


def _retry_pick(now, skip):
    """Index of the due feed whose temporary failure is oldest, or None."""
    from app.db import get_many
    keys = ['fundamentals:feed:' + url for _, _, url in FEEDS]
    states = get_many(keys, timeout_seconds=5)
    best = None
    for i, key in enumerate(keys):
        if i in skip:
            continue
        state = states.get(key) or {}
        if state.get('retry') and now >= state.get('next_attempt', 0) and len(_recent(state, now)) < MAX_ATTEMPTS:
            if best is None or state.get('failed_at', 0) < best[1]:
                best = (i, state.get('failed_at', 0))
    return None if best is None else best[0]


def _health_name(url):
    return 'fundamentals:' + url.rsplit('/', 1)[-1]


def _run():
    start=time.monotonic(); now=time.time()
    cursor=get('fundamentals:cursor',{'value':0})['value']%len(FEEDS)
    results=[]
    # One slot goes to a feed whose temporary failure is due again, so it need not wait for the
    # whole rotation (17 feeds, ~2 days). The other keeps the normal rotation moving.
    retry = _retry_pick(now, {cursor, (cursor + 1) % len(FEEDS)})
    plan = ([(retry, False)] if retry is not None else []) + [((cursor + k) % len(FEEDS), True)
                                                              for k in range(MAX_REQUESTS - (retry is not None))]
    for i, rotates in plan:
        market,category,url=FEEDS[i]
        seconds, socket_timeout, needed = _budget(market, url)
        if RUN_BUDGET - (time.monotonic()-start) < needed: break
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
        if now>=state.get('next_attempt',0) and len(_recent(state, now)) >= MAX_ATTEMPTS:
            # The rolling cap holds even if an earlier attempt was cut off before it could record a result.
            put(key,{**state,'next_attempt':min(_recent(state, now))+DAY})
            status='cached：今日嘗試次數已用完'
        elif now>=state.get('next_attempt',0):
            attempts = _recent(state, now) + [now]
            # 先寫冷卻，途中中斷也不連續重打；之後依結果改寫。
            state = {**{k: v for k, v in state.items() if k not in ('retry', 'failed_at')}, 'attempts': attempts}
            put(key,{**state, 'next_attempt':now+RETRY_AFTER*2})
            try:
                payload=_hard_limit(lambda: fetch_json(source,max_bytes=max_bytes(url),seconds=seconds,array=True,
                                                       socket_timeout=socket_timeout), needed)
                if is_empty_placeholder(payload,source):
                    # Official "no OTC company in this sector": not a format
                    # failure. Keep existing data; return to the documented URL.
                    status='empty：官方回報此產業目前沒有上櫃公司'
                    put(key,{'next_attempt':now+DAY,'updated_at':now,'complete':True,'complete_at':now,
                             'count':0,'empty':True,'attempts':attempts})
                    source_health.record(_health_name(url), 'ok', now=now)
                    results.append({'market':market,'category':category,'status':status})
                    if rotates: put('fundamentals:cursor',{'value':(i+1)%len(FEEDS)})
                    continue
                count=merge(market,payload['records'],category,source,now)
                if not count:
                    if not payload['complete']:
                        # A cut-off prefix cannot prove the format changed. Keep the stop reason so a
                        # slow or cut stream is retried like a timeout.
                        if payload.get('reason') in RETRY_REASONS:
                            raise NoRecordsError('回應未完整，無法核對格式', payload['reason'])
                        raise ResourceLimitError('回應未完整，無法核對格式')
                    raise ValueError('沒有可解析的基本面資料')
                status=f"{count}筆；完整={payload['complete']}"
                done = {'updated_at':now,'complete':payload['complete'],'count':count,'attempts':attempts,
                        **({'source':source} if source!=url else {})}
                if payload['complete']:
                    put(key,{**done,'next_attempt':now+DAY,'complete_at':now})
                    source_health.record(_health_name(url), 'ok', now=now)
                else:
                    detail={'error_code':'budget','stage':'共享基本面',
                            'reason':'共享基本面：回應在'+(payload.get('reason') or '預算內')+'中斷，只合併已完整的公司'}
                    # A slow or cut stream may finish next time; the fixed size cap will not.
                    if payload.get('reason') in RETRY_REASONS:
                        when, again = _next_after(state, now, RETRY_AFTER)
                        put(key,{**done,'next_attempt':when,**({'retry':True,'failed_at':now} if again else {}),
                                 **({'complete_at':state['complete_at']} if 'complete_at' in state else {})})
                    else:
                        put(key,{**done,'next_attempt':now+DAY,
                                 **({'complete_at':state['complete_at']} if 'complete_at' in state else {})})
                    source_health.record(_health_name(url), 'partial', now=now)
            except Exception as exc:
                status='failed:'+type(exc).__name__
                detail=describe(exc,'共享基本面')
                response = getattr(exc, 'response', None)
                code = getattr(response, 'status_code', None)
                if is_transient(exc) or isinstance(exc, TimeoutError):
                    when, again = _next_after(state, now, LIMITED_AFTER if code == 429 else RETRY_AFTER)
                    put(key, {**state, 'next_attempt': when, **({'retry': True, 'failed_at': now} if again else {})})
                elif alternative and detail['error_code']=='contract':
                    # Alternate between the documented endpoint and its 'A'
                    # variant; never stay on a failing alternative forever.
                    other=alternative if source==url else url
                    put(key,{**{k:v for k,v in state.items() if k!='source'},'next_attempt':now+DAY,
                             **({'source':other} if other!=url else {})})
                else:
                    put(key,{**state,'next_attempt':now+DAY})
                source_health.record(_health_name(url), 'fail', type(exc).__name__, now=now)
                logging.warning('基本面來源暫不可用，保留既有資料：%s %s',market,category)
                if isinstance(exc, HardTimeout):
                    # The abandoned download may still be running: start nothing else this run.
                    results.append({'market':market,'category':category,'status':status,'failure':detail,
                                    **({} if rotates else {'retry':True})})
                    if rotates: put('fundamentals:cursor',{'value':(i+1)%len(FEEDS)})
                    break
        results.append({'market':market,'category':category,'status':status, **({'failure':detail} if detail else {}),
                        **({} if rotates else {'retry':True})})
        if rotates: put('fundamentals:cursor',{'value':(i+1)%len(FEEDS)})
    print(results)
    return results

if __name__=='__main__': run()
