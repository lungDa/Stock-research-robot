import asyncio,json,logging,os,time
from fastapi import FastAPI,Depends,HTTPException,Request,BackgroundTasks,Query
from pydantic import BaseModel,Field
from app.db import init_db,get,put
from app.api.security import current_user,current_admin,is_admin
from app.services.research import research
from app.services.watchlist import watches,add,remove,toggle
from app.channels import line,commands
from app.config import settings
from contextlib import asynccontextmanager
log=logging.getLogger(__name__)
WEBHOOK_MAX_BYTES=1048576


class _RedactAuthQuery(logging.Filter):
    """Drop query strings of /auth/ requests from access logs (OAuth code, state, ticket)."""
    def filter(self,record):
        args=record.args
        if isinstance(args,tuple) and len(args)>=3 and isinstance(args[2],str) and args[2].startswith('/auth/') and '?' in args[2]:
            record.args=args[:2]+(args[2].split('?',1)[0]+'?[redacted]',)+args[3:]
        return True


logging.getLogger('uvicorn.access').addFilter(_RedactAuthQuery())
@asynccontextmanager
async def lifespan(app):
    init_db()
    settings.users  # 設定錯誤在啟動時顯示
    from app.day_trader.admin_bootstrap import provision_designated_admin_from_env
    provision_designated_admin_from_env()
    # Reply to LINE events a stopped instance stored but had not answered yet.
    from app.channels.webhook_queue import pending_ids,process,watch_after_start
    leftover=await asyncio.to_thread(pending_ids)
    drainer=asyncio.create_task(asyncio.to_thread(process,leftover)) if leftover else None
    # During a deploy the old instance can stop mid-reply after this one
    # started; check the queue for one minute only (disabled under tests).
    import threading
    stop=threading.Event()
    watcher=(asyncio.create_task(asyncio.to_thread(watch_after_start,stop))
             if os.getenv('LINE_QUEUE_STARTUP_WATCH','1')=='1' else None)
    # Fixed-time workflow dispatches (off unless RENDER_WORKFLOW_SCHEDULER=1).
    from app.services import workflow_scheduler
    scheduler_stop=threading.Event()
    scheduler=workflow_scheduler.start(os.environ,scheduler_stop)
    yield
    scheduler_stop.set()
    if scheduler:scheduler.join(timeout=5)
    stop.set()
    if watcher:await asyncio.wait({watcher},timeout=5)
    if drainer:await asyncio.wait({drainer},timeout=5)
app=FastAPI(title='股海燈塔 API',lifespan=lifespan)
from app.api.v26_coverage import router as coverage_router
app.include_router(coverage_router)
from app.api.scheduled_reports import router as scheduled_reports_router
app.include_router(scheduled_reports_router)
from app.api.agent_mount import mount_agent_manager
mount_agent_manager(app)

# Persisted maintenance flag survives Render restarts. The middleware runs
# before authentication, public routes, webhook handlers and background tasks.
# Fail closed if the flag cannot be read: do not accidentally admit writes.
@app.middleware('http')
async def maintenance_gate(request:Request,call_next):
    from fastapi.responses import JSONResponse
    path=request.url.path
    if path in ('/health','/ready','/version','/maintenance/status','/admin/maintenance'):
        return await call_next(request)
    webhook_started = None
    webhook_log = logging.getLogger('uvicorn.error')
    if path == '/line/webhook' and request.method == 'POST':
        # Refuse oversized unsigned payloads before buffering them: by the
        # declared length first, then by the bytes actually received. LINE
        # webhook bodies are small.
        too_large = JSONResponse(status_code=413, content={'detail': '內容超過大小限制'})
        try:
            declared = int(request.headers.get('content-length', '0') or 0)
        except ValueError:
            declared = WEBHOOK_MAX_BYTES + 1
        if declared > WEBHOOK_MAX_BYTES:
            return too_large
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > WEBHOOK_MAX_BYTES:
                return too_large
            chunks.append(chunk)
        body = b''.join(chunks)
        # Same cache Request.body() fills: the route and signature check below
        # read this exact payload instead of an already consumed stream.
        request._body = body
        if line.verify(body, request.headers.get('x-line-signature', '')):
            webhook_started = time.monotonic()
            webhook_log.info('LINE webhook received; signature valid')
            try:
                payload = json.loads(body)
            except (ValueError, UnicodeError):
                payload = None
            if isinstance(payload, dict) and payload.get('events') == []:
                # LINE verifies the endpoint with a signed request containing no events.
                webhook_log.info('LINE webhook verification completed in %.3fs', time.monotonic()-webhook_started)
                return JSONResponse({'ok': True})
    try:
        active=bool((await asyncio.to_thread(get,'system:maintenance',{})).get('enabled',False))
    except Exception:
        log.warning('maintenance state unavailable')
        if path=='/line/webhook':
            return await unavailable_webhook(request,False)
        return JSONResponse(status_code=503,content={'detail':'系統狀態暫不可確認，請稍後再試'})
    if webhook_started is not None:
        webhook_log.info('LINE webhook maintenance lookup completed in %.3fs', time.monotonic()-webhook_started)
    if active:
        if path=='/line/webhook':
            return await unavailable_webhook(request,True)
        return JSONResponse(status_code=503,content={'detail':'系統維護中，請稍後再試'},
                            headers={'Retry-After':'300','Cache-Control':'no-store'})
    response = await call_next(request)
    if webhook_started is not None:
        webhook_log.info('LINE webhook completed status=%d elapsed=%.3fs', response.status_code, time.monotonic()-webhook_started)
    return response


async def unavailable_webhook(request,maintenance):
    from fastapi.responses import JSONResponse
    from app.channels.webhook import notify_unavailable,MAINTENANCE,UNAVAILABLE
    body=await request.body()
    # Never send a message on behalf of an unsigned request.
    if not line.verify(body,request.headers.get('x-line-signature','')):
        return JSONResponse(status_code=503,content={'detail':'服務暫不可用'})
    try:
        events=json.loads(body)['events']
        if not isinstance(events,list):raise ValueError()
    except (ValueError,TypeError,KeyError):
        return JSONResponse(status_code=400,content={'detail':'invalid events'})
    ok=await asyncio.to_thread(notify_unavailable,events,MAINTENANCE if maintenance else UNAVAILABLE)
    return JSONResponse(status_code=200 if ok else 503,content={'ok':ok})

@app.get('/maintenance/status')
def maintenance_status():
    try:
        return {'maintenance':bool(get('system:maintenance',{}).get('enabled',False))}
    except Exception:
        return {'maintenance':True}

class MaintenanceSwitch(BaseModel):
    enabled:bool

@app.put('/admin/maintenance')
def set_maintenance(body:MaintenanceSwitch,user=Depends(current_admin)):
    # Authenticated administrator can also disable maintenance after validation.
    put('system:maintenance',{'enabled':body.enabled,'updated_at':time.time(),'by':user})
    return {'maintenance':body.enabled}
from app.api.line_login import router as login_router
app.include_router(login_router)
from app.api.public import router as public_router
app.include_router(public_router)
from app.api.trade import router as trade_router
app.include_router(trade_router)
from app.trading.api import router as paper_router
app.include_router(paper_router)
# 單一程序限制同時向行情商發出請求；免費部署維持一個 worker。
from app.api.limits import quote_lock
class Symbol(BaseModel): symbol:str=Field(max_length=25)
class Notice(BaseModel): enabled:bool
def _rss_mb():
    """This process's resident memory (Linux VmRSS), MB; None elsewhere. No data, one small file."""
    try:
        with open('/proc/self/status', encoding='ascii') as status:
            for line in status:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


@app.get('/health')
def health():
    rss = _rss_mb()
    return {'status':'ok', **({'rss_mb': rss} if rss is not None else {})}

@app.get('/version')
def version():
    from app.release import VERSION
    return {'version':VERSION}
@app.get('/me')
def me(user=Depends(current_user)): return {'user':user,'is_admin':is_admin(user)}

@app.get('/admin/status')
def admin_status(user=Depends(current_admin)):
    from app.services.operations import overview
    return overview()

@app.get('/ready')
def ready():
    from app.db import Session
    from sqlalchemy import text
    import time
    try:
        started=time.monotonic()
        with Session() as session:session.execute(text('SELECT 1'))
        # Render-to-database readiness latency: connection management (pool pre-ping) plus one
        # round trip and session cleanup. Latency only, no data.
        rss=_rss_mb()
        return {'status':'ok','database':'ok','database_ms':int((time.monotonic()-started)*1000),
                **({'rss_mb':rss} if rss is not None else {})}
    except Exception:raise HTTPException(503,'資料庫暫不可用')
@app.get('/defensive/swing/{symbol}')
def defensive_swing(symbol: str, holding: bool = False, benchmark: str = 'combined',
                    user=Depends(current_user)):
    from app.services.defensive_swing import report
    from app.services.freshness import local_now

    try:
        return report(symbol.upper(), local_now(), holding=holding, benchmark=benchmark)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get('/defensive/risk')
def defensive_risk(user=Depends(current_user)):
    from app.services.defensive_notifications import RISK_SNAPSHOT

    from app.db import get_many

    check_key = RISK_SNAPSHOT + ':status'
    source_key = 'defensive:input_refresh:status'
    docs = get_many([RISK_SNAPSHOT, check_key, source_key])
    snapshot = docs.get(RISK_SNAPSHOT, {'state': 'risk_unavailable'})
    return {**snapshot, 'latest_check': docs.get(check_key), 'input_refresh': docs.get(source_key)}


@app.get('/defensive/line-preference')
def defensive_line_preference(user=Depends(current_user)):
    from app.services.defensive_notifications import preference
    return preference(user)


@app.put('/defensive/line-preference')
def defensive_line_preference_update(body: Notice, user=Depends(current_user)):
    from app.services.defensive_notifications import save_preference
    return save_preference(user, body.enabled)


@app.get('/defensive/market-ranking')
def defensive_market_ranking(user=Depends(current_user)):
    return get('defensive:market_ranking', {'state': 'ranking_missing'})


@app.get('/defensive/research/{symbol}')
def defensive_research(
    symbol: str,
    min_pairs: int = Query(60, ge=2, le=1300),
    severe_drop: float = Query(.02, gt=0, le=1),
    user=Depends(current_user),
):
    from app.services.defensive_research import report
    from app.services.freshness import local_now

    try:
        return report(symbol.upper(), local_now(), min_pairs=min_pairs, severe_drop=severe_drop)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get('/watchlist')
def watchlist(user=Depends(current_user)): return watches(user)
@app.post('/watchlist')
def watch_add(body:Symbol,user=Depends(current_user)):
    try: return {'symbol':add(user,body.symbol)}
    except ValueError as e: raise HTTPException(400,str(e))
@app.delete('/watchlist/{symbol}')
def watch_remove(symbol:str,user=Depends(current_user)):
    try: remove(user,symbol); return {'ok':True}
    except ValueError as e: raise HTTPException(400,str(e))
@app.post('/notifications')
def notifications(body:Notice,user=Depends(current_user)):
    toggle(user,body.enabled)
    if not body.enabled:
        from app.services.market_recommendations import enable
        enable(user,False)
    return {'ok':True}
@app.get('/quote/{symbol}')
async def quote(symbol:str,user=Depends(current_user)):
    from app.services.trading_calendar import calendar_snapshot_scope
    try:
        async with quote_lock:
            with calendar_snapshot_scope():
                data=await asyncio.to_thread(research,symbol)
                from app.services.multifactor import rated
                return await asyncio.to_thread(rated,data,user)
    except ValueError as e: raise HTTPException(400,str(e))
    except Exception:
        log.exception('quote failed'); raise HTTPException(503,'行情暫不可用，請稍後再試')

@app.post('/fundamentals/prepare/{symbol}')
async def prepare_fundamentals(symbol:str,user=Depends(current_user)):
    from app.api.public import prepare_fundamentals as prepare_shared
    return await prepare_shared(symbol)

@app.post('/fundamentals/request/{symbol}')
def request_fundamentals(symbol:str,background_tasks:BackgroundTasks,user=Depends(current_user)):
    from app.api.public import request_fundamentals as request_shared
    return request_shared(symbol,background_tasks)

@app.get('/fundamentals/status/{symbol}')
def download_status(symbol:str,user=Depends(current_user)):
    from app.api.public import download_status as shared_status
    return shared_status(symbol)
@app.get('/scan')
def scan(user=Depends(current_user)):
    from app.services.multifactor import rated_many
    report=get('scan:latest',{})
    if report:
        from app.services.multifactor import rated_report
        report=rated_report(report,user)
    return report
@app.post('/line/webhook')
async def webhook(request:Request,background_tasks:BackgroundTasks):
    body=await request.body()
    if not line.verify(body,request.headers.get('x-line-signature','')): raise HTTPException(401,'invalid signature')
    try: events=json.loads(body).get('events',[])
    except (ValueError,AttributeError): raise HTTPException(400,'invalid JSON')
    if not isinstance(events,list):raise HTTPException(400,'invalid events')
    # LINE times out after 2 seconds: store the events, answer 200, then reply
    # from a background thread within the reply token's one-minute window.
    from app.channels.webhook_queue import enqueue,process
    try:
        ids=await asyncio.to_thread(enqueue,events)
    except Exception as exc:
        from app.channels.webhook import report,notify_unavailable,UNAVAILABLE
        report('queue_storage',exc)
        await asyncio.to_thread(notify_unavailable,events,UNAVAILABLE)
        raise HTTPException(503,'retry later')
    if ids:background_tasks.add_task(process,ids)
    return {'ok':True}

@app.get('/strategy')
def strategy(user=Depends(current_user)):
    from app.services.multifactor import settings_for
    return settings_for(user)

@app.put('/strategy')
async def update_strategy(request:Request,user=Depends(current_user)):
    from app.services.multifactor import save_settings
    body=await limited_body(request,32768)
    try:return save_settings(user,json.loads(body))
    except (ValueError,TypeError,KeyError):raise HTTPException(400,'設定格式或門檻錯誤')

@app.post('/annual/{symbol}')
async def import_annual(symbol:str,request:Request,user=Depends(current_user)):
    from app.services.annual_data import import_csv
    body=await limited_body(request,131072)
    try:return import_csv(user,symbol,body.decode('utf-8-sig'))
    except (ValueError,UnicodeDecodeError) as exc:raise HTTPException(400,str(exc))

@app.get('/ratings')
def ratings(user=Depends(current_user)):
    from app.services.multifactor import rated_many
    from app.db import get_many
    from app.services.research import quotes_for
    return rated_many(quotes_for(watches(user)[:30]),user)

@app.get('/annual-supplement/{symbol}')
def annual_supplement_get(symbol:str,user=Depends(current_user)):
    from app.services.annual_data import supplemental_rows
    try:return supplemental_rows(user,symbol)
    except ValueError as exc:raise HTTPException(400,str(exc))

@app.put('/ttm-eps/{symbol}')
async def ttm_eps_save(symbol:str,request:Request,user=Depends(current_user)):
    from app.services.annual_data import save_ttm_eps
    try:return save_ttm_eps(user,symbol,json.loads(await limited_body(request,4096)))
    except (ValueError,TypeError) as exc:raise HTTPException(400,str(exc))

@app.put('/ttm-eps-components/{symbol}')
async def ttm_components_save(symbol:str,request:Request,user=Depends(current_user)):
    from app.services.annual_data import save_ttm_components
    try:return save_ttm_components(user,symbol,json.loads(await limited_body(request,16384)))
    except (ValueError,TypeError) as exc:raise HTTPException(400,str(exc))

@app.patch('/annual-supplement/{symbol}')
async def annual_supplement_save(symbol:str,request:Request,user=Depends(current_user)):
    from app.services.annual_data import supplement
    body=await limited_body(request,32768)
    try:return supplement(user,symbol,json.loads(body))
    except (ValueError,TypeError) as exc:raise HTTPException(400,str(exc))

async def limited_body(request,limit):
    chunks=[];size=0
    async for chunk in request.stream():
        size+=len(chunk)
        if size>limit:raise HTTPException(413,'內容超過大小限制')
        chunks.append(chunk)
    return b''.join(chunks)

@app.middleware('http')
async def private_response_headers(request,call_next):
    response=await call_next(request)
    if request.url.path.startswith('/auth'):
        response.headers['Cache-Control']='no-store'
        response.headers['Referrer-Policy']='no-referrer'
    return response

@app.get('/assistant/preferences')
def assistant_preferences(user=Depends(current_user)):
    from app.services.assistant import preferences
    return preferences(user)

@app.put('/assistant/preferences')
async def assistant_preferences_update(request:Request,user=Depends(current_user)):
    from app.services.assistant import save
    try:return save(user,json.loads(await limited_body(request,2048)))
    except (ValueError,TypeError):raise HTTPException(400,'助理設定格式錯誤')


@app.get('/recommendations/preferences')
def recommendations_preferences(user=Depends(current_user)):
    from app.services.market_recommendations import preferences
    return preferences(user)

@app.put('/recommendations/preferences')
def recommendations_preferences_update(body:Notice,user=Depends(current_user)):
    from app.services.market_recommendations import enable
    return enable(user,body.enabled)

@app.get('/recommendations/latest')
def recommendations_latest(user=Depends(current_user)):
    return get('recommendations:latest:'+user,{})

@app.get('/four-rankings/latest')
def four_rankings_latest(user=Depends(current_user)):
    from app.day_trader.reporting import latest
    return latest(user)

@app.post('/four-rankings/refresh')
def four_rankings_refresh(user=Depends(current_user)):
    from app.day_trader.reporting import refresh_cached
    return refresh_cached(user)

@app.get('/four-rankings/preferences')
def four_rankings_preferences(user=Depends(current_user)):
    from app.day_trader.reporting import preferences
    return preferences(user)

@app.put('/four-rankings/preferences')
def four_rankings_preferences_update(body:Notice,user=Depends(current_user)):
    from app.day_trader.reporting import set_enabled
    return set_enabled(user,body.enabled)


# V2.5: only the predesignated, authenticated LINE user may initialize.
# No endpoint exists to select/change the designated administrator.
class AdminOTP(BaseModel):
    code: str = Field(min_length=6, max_length=6, pattern=r"^[0-9]{6}$")

@app.get('/admin/bootstrap/status')
def admin_bootstrap_status(user=Depends(current_user)):
    """Return only the caller's own designation; do not disclose administrator identity."""
    from app.day_trader.admin_bootstrap import _record, _valid_line_id
    import hmac
    row = _record()
    designated = bool(row and _valid_line_id(user)
                      and hmac.compare_digest(row['user'], user)
                      and hmac.compare_digest(row['line_id'], user))
    return {'designated': designated, 'initialized': bool(row['initialized']) if designated else False}

@app.post('/admin/bootstrap/otp')
def admin_bootstrap_send_otp(user=Depends(current_user)):
    from app.day_trader.admin_bootstrap import issue_initialization_otp
    try:
        return issue_initialization_otp(user)
    except PermissionError as exc:
        # Safe, actionable status without disclosing any designated LINE identity.
        reason = str(exc)
        if reason == '驗證碼已發送，請稍後重試':
            raise HTTPException(429, '驗證碼已發送，請等待5分鐘後再試；若已收到請直接輸入。')
        if reason == '驗證程序忙碌':
            raise HTTPException(429, '驗證程序忙碌，請稍後重試。')
        raise HTTPException(403, '無法發送初始化驗證碼，請確認登入帳號是否為預先指定的管理員。')
    except Exception as exc:
        import requests
        if isinstance(exc, requests.HTTPError) and exc.response is not None:
            status = exc.response.status_code
            # Classify only known error shapes; do not log raw LINE response bodies.
            category = 'unspecified'
            if status == 400:
                try:
                    body = exc.response.json()
                    if isinstance(body, dict):
                        message = str(body.get('message', '')).lower()
                        details = body.get('details', [])
                        fields = ' '.join(str(d.get('property', '')) for d in details if isinstance(d, dict)).lower() if isinstance(details, list) else ''
                        if 'retry' in message or 'retry' in fields:
                            category = 'retry_key'
                        elif fields == 'to' or 'recipient' in message:
                            category = 'recipient'
                        elif 'messages' in fields:
                            category = 'message_payload'
                except (ValueError, TypeError, AttributeError):
                    pass
            log.warning('admin bootstrap LINE push rejected: status=%s category=%s', status, category)
            if status == 401:
                raise HTTPException(503, 'LINE 推播授權失敗（401），請檢查 Render 的 LINE Messaging API Channel Access Token。')
            if status == 403:
                raise HTTPException(503, 'LINE 推播遭拒（403），請檢查官方帳號權限及收件帳號。')
            if status == 429:
                raise HTTPException(503, 'LINE 推播頻率或額度受限（429），請稍後重試。')
            if status == 400:
                hints = {'retry_key': 'LINE 推播重試識別碼格式遭拒（400）。', 'recipient': 'LINE 推播收件者參數遭拒（400）。', 'message_payload': 'LINE 推播訊息格式遭拒（400）。'}
                raise HTTPException(503, hints.get(category, 'LINE 拒絕推播請求（400）。') + '請查看 Render Logs 的安全錯誤分類。')
            raise HTTPException(503, 'LINE 推播服務回傳錯誤（HTTP ' + str(status) + '），請查看 Render Logs。')
        if isinstance(exc, requests.Timeout):
            log.warning('admin bootstrap LINE push timed out')
            raise HTTPException(503, 'LINE 推播連線逾時，請稍後重試；如已收到驗證碼可直接輸入。')
        if isinstance(exc, RuntimeError) and str(exc) == 'LINE token 未設定':
            log.warning('admin bootstrap LINE token missing')
            raise HTTPException(503, 'LINE 推播尚未設定 Channel Access Token，請檢查 Render 環境變數。')
        log.exception('admin bootstrap LINE delivery failed')
        raise HTTPException(503, 'LINE 驗證碼暫時無法發送，請查看 Render Logs。')

@app.post('/admin/bootstrap/verify')
def admin_bootstrap_verify(body: AdminOTP, user=Depends(current_user)):
    from app.day_trader.admin_bootstrap import verify_initialization_otp
    if not verify_initialization_otp(user, body.code):
        raise HTTPException(403, '驗證碼錯誤、過期或初始化不可用')
    return {'initialized': True}


# V2.5 sensitive-operation authorization: intentionally separate from initial admin OTP.
# Call admin_stepup.require(request, scope) in every future sensitive write endpoint.
class AdminStepUpRequest(BaseModel):
    scope: str = Field(max_length=40)

class AdminStepUpVerify(AdminStepUpRequest):
    code: str = Field(min_length=6, max_length=6, pattern=r"^[0-9]{6}$")

@app.post('/admin/stepup/otp')
def admin_stepup_issue(body:AdminStepUpRequest, request:Request):
    from app.day_trader.admin_stepup import issue
    try:
        return issue(request, body.scope)
    except HTTPException:
        raise
    except Exception as exc:
        from app.channels.webhook import report
        report('admin_stepup_delivery', exc)
        raise HTTPException(503, '管理員驗證碼發送未確認，請稍後重新發送並使用最新驗證碼') from None

@app.post('/admin/stepup/verify')
def admin_stepup_verify(body:AdminStepUpVerify, request:Request):
    from app.day_trader.admin_stepup import verify
    return verify(request, body.scope, body.code)

@app.get('/admin/stepup/status')
def admin_stepup_status(request:Request):
    from app.day_trader.admin_stepup import _identity, _key
    user, sid, session = _identity(request)
    state = get(_key(sid), {})
    remaining = min(state.get('grant_expires', 0), session['expires']) - time.time()
    return {'authorized': remaining > 0 and state.get('user') == user,
            'scope': state.get('scope') if remaining > 0 and state.get('user') == user else None,
            'expires_in': max(0, int(remaining))}


# V2.5 privileged AI quota management. Every mutation enforces the server-side
# device-bound LINE step-up grant; Streamlit visibility alone is never authority.
class AdminAILimitUpdate(BaseModel):
    normal_daily_limit: int = Field(ge=0, le=100000, strict=True)
    emergency_daily_limit: int = Field(ge=0, le=100000, strict=True)

@app.put('/admin/ai-limits/{target_user}')
def admin_ai_limits_update(target_user:str, body:AdminAILimitUpdate, request:Request):
    from app.day_trader.admin_stepup import require
    require(request, 'ai_limits')
    from app.day_trader.access_models import UserAILimit
    from app.db import Session
    from app.day_trader.admin_bootstrap import _valid_line_id
    if not _valid_line_id(target_user):
        raise HTTPException(400, 'LINE 使用者識別格式錯誤')
    with Session.begin() as session:
        record=session.get(UserAILimit, target_user)
        if record is None:
            record=UserAILimit(user=target_user)
            session.add(record)
        record.normal_daily_limit=body.normal_daily_limit
        record.emergency_daily_limit=body.emergency_daily_limit
    return {'user':target_user,'normal_daily_limit':body.normal_daily_limit,
            'emergency_daily_limit':body.emergency_daily_limit}

@app.get('/admin/ai-limits/{target_user}')
def admin_ai_limits_read(target_user:str, request:Request):
    from app.day_trader.admin_stepup import _identity
    _identity(request)
    from app.day_trader.access_models import UserAILimit
    from app.db import Session
    from app.day_trader.admin_bootstrap import _valid_line_id
    if not _valid_line_id(target_user):raise HTTPException(400, 'LINE 使用者識別格式錯誤')
    with Session() as session:
        row=session.get(UserAILimit,target_user)
        return {'user':target_user,'normal_daily_limit':row.normal_daily_limit if row else 0,
                'emergency_daily_limit':row.emergency_daily_limit if row else 0}


# Single-superadministrator policy: administrator designation is immutable through
# public APIs. Sensitive security actions require a device-bound LINE step-up.
@app.get('/admin/role-policy')
def admin_role_policy(request:Request):
    from app.day_trader.admin_stepup import _identity
    _identity(request)
    return {'mode':'single_superadmin','delegation_enabled':False,
            'administrator_transfer_enabled':False}

@app.post('/admin/security/revoke-other-devices')
def admin_security_revoke_other_devices(request:Request):
    from app.day_trader.admin_stepup import require, _identity
    from app.api.device_sessions import revoke_others
    require(request,'security_settings')
    user,sid,_=_identity(request)
    revoked=revoke_others(user,sid)
    return {'ok':True,'revoked':revoked}

@app.put('/admin/roles/{target_user}')
def admin_role_mutation_denied(target_user:str, request:Request):
    from app.day_trader.admin_stepup import require
    require(request,'role_management')
    raise HTTPException(403,'單一最高管理員模式不允許指派或轉移管理員權限')


@app.get('/ai/usage')
def personal_ai_usage(user=Depends(current_user)):
    from app.day_trader.ai_usage import usage
    from app.day_trader.dual_ai import readiness
    return {'normal':usage(user),'emergency':usage(user,'emergency'),'service':readiness()}

@app.get('/admin/ai-usage/{target_user}')
def admin_ai_usage(target_user:str,request:Request):
    from app.day_trader.admin_stepup import _identity
    from app.day_trader.admin_bootstrap import _valid_line_id
    from app.day_trader.ai_usage import usage
    _identity(request)
    if not _valid_line_id(target_user):raise HTTPException(400,'LINE 使用者識別格式錯誤')
    return {'user':target_user,'normal':usage(target_user),
            'emergency':usage(target_user,'emergency')}


# Explicit AI commentary endpoint. Quantitative quote endpoints remain free of AI quota.
class AIReviewRequest(BaseModel):
    symbol: str = Field(min_length=1,max_length=25)
    kind: str = Field(default="normal",pattern="^(normal|emergency)$")

@app.post('/ai/review')
async def ai_review(body:AIReviewRequest,user=Depends(current_user)):
    from app.services.research import cached_quote
    from app.services.multifactor import rated
    from app.day_trader.metered_ai import metered_review
    try:
        quote=await asyncio.to_thread(cached_quote,body.symbol)
        if not quote or quote.get("data_status") in ("stale","fundamentals_only"):
            raise HTTPException(409,"缺少有效行情資料，請先更新行情；不扣除 AI 額度")
        rated_quote=await asyncio.to_thread(rated,quote,user)
        grade=(rated_quote.get("rating") or {}).get("grade")
        rating=rated_quote.get("rating") or {}
        checks=rating.get("checks") or []
        # Send only finite, verified factor values; never fabricate missing data.
        factors=[{"metric":c.get("metric"),"value":c.get("value"),
                  "passed":c.get("passed"),"threshold":c.get("threshold")}
                 for c in checks[:24] if c.get("value") is not None]
        report={"symbol":quote["symbol"],"signal":grade or "資料不足",
                "fundamental_score":rating.get("score"),
                "technical":{"price":rated_quote.get("price"),
                             "date":rated_quote.get("date"),
                             "ma20":rated_quote.get("ma20"),
                             "ma60":rated_quote.get("ma60")},
                "factors":factors,"coverage":rating.get("coverage"),
                "data_status":rated_quote.get("data_status")}
        return await asyncio.to_thread(metered_review,user,report,kind=body.kind,enabled=True)
    except ValueError as exc:
        raise HTTPException(400,str(exc))
