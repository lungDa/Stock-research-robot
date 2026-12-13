"""追蹤標的升降級才推播；每檔獨立訊息、每日硬上限、不可變重試內容。"""
import logging,time,uuid
from datetime import datetime,timezone
import requests
from sqlalchemy.exc import DBAPIError,TimeoutError as PoolTimeout
from app.config import settings
from app.services.accounts import can_use_personal
from app.db import init_db,get,get_many,put,claim,shared_reads,market_wide_keys,DeadlineExceeded
from app.services.trading_calendar import calendar_snapshot
from app.channels.line import quota
from app.channels.line import push_payload as push  # sends stored text, one object or a list
from app.services import line_cards
from app.services.watchlist import subscribed,watches
from app.services.research import cached_quote
from app.services.multifactor import settings_for,rated,rated_many,config_hash
from app.services.freshness import local_now
from app.services.assistant import display_symbol
from app.services.proactive import nudge
log=logging.getLogger(__name__)
RANK={"觀望":0,"買":1,"強力買":2}
# Symbols read and rated together. Six Taiwan symbols fit one 80-key rating
# read; three keeps each block well inside the 20 s reserve before the budget.
CHUNK=3

def fresh(d,now):
    if not d or now-d.get('cached_at',0)>36*3600 or d.get('data_status')=='stale':return False
    try:return 0<=(local_now().date()-datetime.fromisoformat(d['date']).date()).days<=7
    except (KeyError,ValueError):return False

def rate(quotes,user,config,timing):
    """Rate a block in one read; returns a lookup used in the act phase.

    If the batch fails, each symbol is rated on its own when acted on, so an
    error surfaces at the same symbol (and after the same pushes) as before."""
    results={}
    if quotes:
        started=time.monotonic()
        try:
            for d,r in zip(quotes,rated_many(quotes,user,config)):results[id(d)]=r
        except (DBAPIError,PoolTimeout,DeadlineExceeded):
            raise  # a database fault would only repeat per symbol; fail as before
        except Exception:
            log.warning('批次評等失敗，改逐檔評等',exc_info=True)
            results={}
        finally:timing['rating']+=time.monotonic()-started
    def lookup(d):
        if id(d) in results:return results[id(d)]
        started=time.monotonic()
        try:return rated(d,user,config)
        finally:timing['rating']+=time.monotonic()-started
    return lookup

def slot(user,day,cap):
    for i in range(cap):
        if claim(f'signal:slot:{day}:{user}:{i}',{'at':time.time()}):return True
    return False

def message(d,previous):
    r=d['rating']; missing=[x['label'] for x in r['checks'] if x['passed'] is None]
    return (f"股海燈塔｜{d['name']}（{display_symbol(d['symbol'])}）\n"
        f"{previous or '首次符合'} → {r['grade']}\n行情日 {d['date']}｜{d['currency']} {d['price']:.2f}\n"
        f"規則分數 {r['score'] if r['score'] is not None else '無'}｜完整度 {r['coverage']}%\n"
        +('缺資料：'+'、'.join(missing[:3]) if missing else '')).rstrip('\n')

def payload(d,previous):
    """One card for one grade change; the plain text is the fallback."""
    r=d['rating'];missing=[x['label'] for x in r['checks'] if x['passed'] is None]
    alt=f"股海燈塔｜{d.get('name') or d['symbol']} {previous or '首次符合'} → {r['grade']}"
    return line_cards.single_push(
        lambda:line_cards.flex([line_cards.signal_card(d,previous,missing,display_symbol(d['symbol']))],alt),
        message(d,previous),'signal')

@calendar_snapshot
def run():
    # Each symbol's quote and rating re-read the same whole-market documents;
    # fetch them once per run instead of once (or twice) per symbol.
    init_db()
    with shared_reads(market_wide_keys()) as reads:
        _run(reads)

def _run(reads):
    deadline=time.monotonic()+95; now=time.time();day=local_now().date().isoformat()
    remaining=None
    sent=failed=unchanged=gaps=0
    # Where the time budget goes, so a run that stops early can be diagnosed
    # from the job log without production database access.
    timing={'state':0.0,'quote':0.0,'rating':0.0,'push':0.0,'nudge':0.0};skipped={'no_fresh_quote':0,'pending_wait':0};checked=0
    batches=[]
    def report(status):
        print({'status':status,'subscribers':len(users),'sent':sent,'failed':failed,'unchanged':unchanged,
               'data_gaps':gaps,'checked':checked,'skipped':dict(skipped),
               'seconds':{k:round(v,2) for k,v in timing.items()},'batches':list(batches),'shared_reads':dict(reads)})
    users=subscribed()
    for user in users:
        if not can_use_personal(user):continue
        c=settings_for(user);revision=config_hash(c)
        symbols=watches(user)[:30]
        cursor_key='signal:cursor:'+user
        next_symbol=get(cursor_key,{}).get('next_symbol')
        if next_symbol in symbols:
            at=symbols.index(next_symbol)
            symbols=symbols[at:]+symbols[:at]
        position=0
        while position<len(symbols):
            if time.monotonic()>deadline-20:
                put(cursor_key,{'next_symbol':symbols[position],'at':time.time()})
                report('budget_exhausted')
                return
            # Read phase (no writes, no pushes): states, quotes and one batched
            # rating for a small block. Stops early when the budget runs low;
            # the cursor then points at the first symbol not yet acted on.
            chunk=symbols[position:position+CHUNK]
            started=time.monotonic()
            states=get_many(['signal:state:'+user+':'+symbol for symbol in chunk])
            timing['state']+=time.monotonic()-started
            prepared=[]
            for symbol in chunk:
                state=states.get('signal:state:'+user+':'+symbol,{})
                pending=state.get('pending')
                quote=None
                if not pending or pending.get('grade')=='資料不足':
                    if prepared and time.monotonic()>deadline-20:break
                    started=time.monotonic()
                    try:
                        quote=cached_quote(symbol)
                        if not fresh(quote,now):quote=None
                    except Exception as exc:
                        # Act on the symbols before it first, then fail here as
                        # the one-by-one loop did.
                        prepared.append((symbol,state,exc));break
                    finally:timing['quote']+=time.monotonic()-started
                prepared.append((symbol,state,quote))
            ratings=rate([q for _,_,q in prepared if isinstance(q,dict)],user,c,timing)
            batches.append(len(prepared))
            # Act phase: the same per-symbol steps and writes as before, in order.
            for index,(symbol,state,d) in enumerate(prepared):
                # Reads stop at deadline-20; acting may run to the full budget.
                # The block's first symbol always proceeds so a slow read can
                # never leave the cursor stuck on the same symbol.
                if index and time.monotonic()>deadline:
                    put(cursor_key,{'next_symbol':symbol,'at':time.time()})
                    report('budget_exhausted')
                    return
                position+=1
                checked+=1
                key='signal:state:'+user+':'+symbol
                pending=state.get('pending')
                if pending and pending.get('grade')=='資料不足':
                    # Retire a queued data-gap message from before this rule; the
                    # stored grade stays the last real one.
                    state={k:v for k,v in state.items() if k!='pending'};put(key,state);pending=None
                if pending:
                    # 不跨日或超過23小時重試，避免LINE去重期限過後重送。
                    if pending['day']!=day or now-pending['created_at']>23*3600:
                        put(key,{'grade':pending['grade'],'config_hash':pending['config_hash'],'uncertain_delivery':True})
                        continue
                    if pending.get('blocked') or now-pending.get('last_attempt',0)<60:skipped['pending_wait']+=1;continue
                else:
                    if isinstance(d,Exception):raise d
                    if d is None:skipped['no_fresh_quote']+=1;continue
                    d=ratings(d)
                    grade=d['rating']['grade'];previous=state.get('grade')
                    # A data gap is not a market signal: keep the last real grade and
                    # push nothing. A legacy 資料不足 baseline counts as no baseline.
                    if grade=='資料不足':
                        gaps+=1;continue
                    if previous=='資料不足':
                        # Legacy baseline from a data gap: record the first real
                        # grade silently instead of announcing a "recovery".
                        put(key,{'grade':grade,'config_hash':revision});unchanged+=1;continue
                    # 儲存規則改變後建立新基準，不以規則修改冒充行情訊號。
                    if state and state.get('config_hash')!=revision:
                        put(key,{'grade':grade,'config_hash':revision});continue
                    changed=previous!=grade and (previous is not None or grade in ('買','強力買'))
                    if not changed:
                        unchanged+=1
                        if not state:put(key,{'grade':grade,'config_hash':revision})
                        continue
                    if c['notify_direction']=='up' and RANK[grade]<=RANK.get(previous,-1):
                        put(key,{'grade':grade,'config_hash':revision});continue
                    if remaining is None:remaining=quota()
                    if remaining<=5:
                        report('quota_exhausted')
                        return
                    if not slot(user,day,c['daily_cap']):continue
                    pending={'day':day,'created_at':now,'retry_key':str(uuid.uuid4()),
                             'grade':grade,'config_hash':revision,'text':payload(d,previous),'last_attempt':0}
                    state={**state,'pending':pending};put(key,state)
                if remaining is None:remaining=quota()
                if remaining<=5:
                    report('quota_exhausted')
                    return
                pending['last_attempt']=time.time();put(key,{**state,'pending':pending});remaining-=1
                started=time.monotonic()
                try:
                    try:receipt=push(user,pending['text'],pending['retry_key'])
                    finally:timing['push']+=time.monotonic()-started
                    entry={'grade':pending['grade'],'config_hash':pending['config_hash'],'sent_at':time.time()}
                    if isinstance(receipt,dict):entry['acceptance']=receipt
                    put(key,entry)
                    sent+=1
                except Exception as exc:
                    # 明確4xx（409由line.send處理）不盲目重試；網路不確定回應沿用同payload/key。
                    if isinstance(exc,requests.HTTPError) and exc.response is not None and 400<=exc.response.status_code<500:
                        pending['blocked']=True
                        put(key,{**state,'pending':pending})
                    failed+=1
                    log.warning('單檔通知未確認，保留狀態；不新增重複訊息')

        if next_symbol in symbols:put(cursor_key,{'next_symbol':None,'at':time.time()})
        if not symbols:
            started=time.monotonic()
            remaining=nudge(user,day,now,remaining,c['daily_cap'],slot,push,deadline,local_now())
            timing['nudge']+=time.monotonic()-started
    report('finished')

if __name__=='__main__':
    logging.basicConfig(level=logging.INFO);run()
