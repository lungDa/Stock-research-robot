"""LINE order card (LIFF form) and order intents. This router never sends an order.

Flow: the LIFF page sends LINE's ID token -> /trade/session checks it with LINE
and that it belongs to the one configured owner -> the page loads quotes and
previews the order -> /trade/intents checks the order PIN and stores the
intent as pending_review. A later, separate step executes intents.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from zoneinfo import ZoneInfo
from decimal import Decimal

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import HTMLResponse

from app.config import settings
from app.db import acquire_lease, claim, get, put, release_lease, renew_lease, reserve_budget
from app.services.freshness import local_now
from app.services.trading_calendar import session as is_session
from app.trading import order_intents as oi

router = APIRouter(prefix='/trade')
SESSION_SECONDS = 600
CONFIRM_SECONDS = 300
CONFIRM_LOCK_SECONDS = 20
PIN_WINDOW = 900
PIN_FAILURES = 5
QUOTE_MAX_AGE_DAYS = 5
ETF_CODE = re.compile(r'00[0-9]{2,4}[A-Z]?')
STOCK_CODE = re.compile(r'[1-9][0-9]{3}')
LIFF_ID = re.compile(r'[0-9]{6,12}-[A-Za-z0-9]{4,16}')
MARKET_CLOSE = (13, 30)
SESSIONS_PER_MINUTE = 6  # per source address
SESSIONS_PER_MINUTE_ALL = 30  # protects LINE's verify endpoint


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def config():
    return {'liff_id': os.getenv('LIFF_ID', '').strip(),
            'owner': os.getenv('TRADE_OWNER_LINE_ID', '').strip(),
            'pin_hash': os.getenv('TRADE_PIN_HASH', '').strip(),
            'max_notional': os.getenv('SPARK_MAX_NOTIONAL_PER_ORDER', '').strip(),
            'max_shares': os.getenv('SPARK_MAX_SHARES_PER_ORDER', '').strip()}


SAVE_ONLY_MAX_NOTIONAL = '50000'   # Cap for test cards (they send nothing) when no limit is set.
LIMITS_MISSING = '下單額度未設定，請先設定 SPARK_MAX_SHARES_PER_ORDER 與 SPARK_MAX_NOTIONAL_PER_ORDER'


def live_orders_on():
    """True when confirmed cards become real orders.

    Needs TRADE_LIVE_ORDERS=true, a signing key and the token that wakes the executor.
    """
    return (os.getenv('TRADE_LIVE_ORDERS', '').strip() == 'true' and len(os.getenv('TRADE_SIGNING_KEY', '')) >= 32
            and bool(os.getenv('GITHUB_DISPATCH_TOKEN', '').strip()))


def ready(cfg=None):
    cfg = cfg or config()
    return bool(LIFF_ID.fullmatch(cfg['liff_id']) and re.fullmatch(r'U[0-9a-f]{32}', cfg['owner']) and cfg['pin_hash']
                and settings.login_channel_id)


def ensure_ready():
    if not ready():
        raise HTTPException(503, 'LINE下單尚未設定')


def verify_line_id_token(id_token):  # pragma: no cover - calls LINE
    from app.api.line_login import line_json
    return line_json('https://api.line.me/oauth2/v2.1/verify',
                     {'id_token': id_token, 'client_id': settings.login_channel_id})


def check_profile(profile, owner, now=None):
    now = time.time() if now is None else now
    if (not isinstance(profile, dict) or profile.get('iss') != 'https://access.line.me'
            or str(profile.get('aud')) != settings.login_channel_id
            or float(profile.get('exp', 0)) <= now or profile.get('sub') != owner):
        raise HTTPException(403, '這個LINE帳號不能下單')


def hash_pin(pin, salt=None, iterations=310_000):
    salt = salt or secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac('sha256', pin.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${base64.b64encode(salt).decode()}${base64.b64encode(derived).decode()}"


def pin_matches(pin, stored):
    try:
        scheme, iterations, salt, expected = stored.split('$')
        if scheme != 'pbkdf2_sha256':
            return False
        derived = hashlib.pbkdf2_hmac('sha256', pin.encode(), base64.b64decode(salt), int(iterations))
        return hmac.compare_digest(derived, base64.b64decode(expected))
    except (ValueError, TypeError):
        return False


async def body_json(request, limit=4096):
    from app.api.line_login import body_json as read
    if request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '格式錯誤')
    return await read(request, limit)


def owner_from(authorization):
    ensure_ready()
    match = re.fullmatch(r'Bearer ([A-Za-z0-9_-]{32,128})', authorization or '')
    if not match:
        raise HTTPException(401, '請重新開啟下單卡片')
    record = get('trade:session:' + digest(match.group(1)), {})
    if record.get('expires', 0) < time.time() or record.get('owner') != config()['owner']:
        raise HTTPException(401, '請重新開啟下單卡片')
    return record['owner']


def _is_session(day):
    state = is_session(day, get)
    if state is None:
        raise HTTPException(503, '交易日曆未更新，暫時不能下單')
    return state


def sessions(now):
    """(target session for a new order, the session before it), from the stored exchange calendar."""
    day = now.date()
    if (now.hour, now.minute) >= MARKET_CLOSE:
        day += timedelta(days=1)
    for _ in range(20):
        if _is_session(day):
            break
        day += timedelta(days=1)
    else:
        raise HTTPException(503, '交易日曆無法確認')
    previous = day - timedelta(days=1)
    for _ in range(20):
        if _is_session(previous):
            return day, previous
        previous -= timedelta(days=1)
    raise HTTPException(503, '交易日曆無法確認')


REFRESH_COOLDOWN = 60


def _quote(code, wanted_dates):
    """Cached quote first; if it is not for a wanted session, refresh it from the official source.

    Symbols outside the tracked lists are only refreshed when someone looks them up, so the
    cache can be several sessions old. Returns a quote for a wanted session, else the best
    stale quote (lookup() then answers 503), else None (unknown symbol).
    """
    from app.services.research import cached_quote, research
    fallback = None
    cached_markets = []
    for suffix in ('.TW', '.TWO'):
        data = cached_quote(code + suffix)
        if data and data.get('price') is not None:
            if str(data.get('date')) in wanted_dates:
                return data
            cached_markets.append(suffix)
            fallback = fallback or data
    for suffix in cached_markets + [m for m in ('.TW', '.TWO') if m not in cached_markets]:
        # At most one upstream refresh per symbol and market per minute.
        if not acquire_lease(f'trade:quote-refresh:{code}{suffix}', REFRESH_COOLDOWN):
            continue
        try:
            data = research(code + suffix, refresh=True)
        except Exception:
            continue  # Unknown on this market or source down; never log details here.
        if data and data.get('price') is not None:
            if str(data.get('date')) in wanted_dates:
                return data
            fallback = fallback or data
    return fallback


def lookup(code, now=None):
    """Trusted reference for the form: the exact close of the session before the target session."""
    code = str(code or '').strip().upper()
    if ETF_CODE.fullmatch(code):
        kind = 'ETF'
    elif STOCK_CODE.fullmatch(code):
        kind = 'STOCK'
    else:
        raise HTTPException(400, '只支援上市櫃股票與ETF代號')
    target, previous = sessions(now or local_now())
    data = _quote(code, {previous.isoformat(), target.isoformat()})
    if data is None:
        raise HTTPException(404, '查不到行情：代號可能有誤，或行情來源暫時連不上，請稍後再試')
    try:
        quote_day = date.fromisoformat(str(data.get('date')))
    except ValueError:
        raise HTTPException(503, '行情日期無法確認')
    if quote_day == previous:
        close = data['price']
    elif quote_day == target:
        rows = [row for row in data.get('history') or [] if str(row.get('date')) == previous.isoformat()]
        if not rows:
            raise HTTPException(503, '找不到前一交易日收盤價')
        close = rows[-1].get('close')
    else:
        raise HTTPException(503, '行情尚未更新到前一交易日，暫時不能下單')
    try:
        close = Decimal(str(close))
    except ArithmeticError:
        raise HTTPException(503, '前一交易日收盤價無效')
    if not close.is_finite() or close <= 0:
        raise HTTPException(503, '前一交易日收盤價無效')
    return oi.Reference(code, kind, close, target), data


FINMIND_DAILY_CAP = 100  # Shared daily FinMind budget; background jobs stop at a lower cap.


def _price(value):
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        return None
    return number if number.is_finite() and number > 0 else None


RANGE_RETRY = 600
RANGE_REASONS = {  # Fixed phrases only: shown on the card and logged, never upstream text.
    'no_token': '伺服器未設定 FinMind', 'cooldown': 'FinMind 額度暫停中', 'budget': '今日 FinMind 額度已用完',
    'busy': '查詢中，請稍後重開', 'http': 'FinMind 連線失敗', 'status': 'FinMind 拒絕查詢',
    'short': 'FinMind 資料不足一年', 'not_latest': 'FinMind 尚未更新到前一交易日',
    'official_pending': '第一次查這檔，正在用證交所/櫃買資料計算，算好會自動顯示',
    'official_failed': '證交所/櫃買資料暫時取不到',
    'official_busy': '正在計算另一檔，輪到這檔後會自動顯示'}


LOG = logging.getLogger('uvicorn.error')  # The handler Render shows; app loggers have none.
def live_quote(code, market):
    """Intraday quote from the SPARK watcher (app.services.spark_live), or None. Display only, never used for checks.

    Render cannot reach the exchange's real-time pages (refused from overseas cloud hosts).
    """
    from app.services import spark_live
    try:
        spark_live.want(code, market)
        return spark_live.read_quote(code, market, local_now())
    except Exception as exc:
        LOG.info('trade_live code=%s reason=store type=%s', code, type(exc).__name__)
        return None


def live_state(live):
    """Why there is (or is not) a live price; wakes the watcher when needed."""
    from app.services import spark_live
    if live:
        return 'live'
    now = local_now()
    try:
        return spark_live.ensure_watcher(now, _is_session(now.date()))
    except HTTPException:
        return 'closed'
    except Exception as exc:
        LOG.info('trade_live reason=dispatch type=%s', type(exc).__name__)
        return 'failed'


LIVE_NOTES = {'starting': '即時行情啟動中，約2到3分鐘後自動顯示', 'failed': '即時行情啟動失敗，稍後重開卡片會再試',
              'off': '即時行情尚未設定', 'limit': '今天即時行情啟動次數已用完', 'closed': None, 'live': None}


def _range_result(code, reason, status=None):
    LOG.info('trade_year_range code=%s reason=%s status=%s', code, reason, status)
    return {'state': 'unavailable', 'reason': reason, 'retry_at': time.time() + RANGE_RETRY}


def _usable(record):
    """A cached range record still in force. Records without a reason predate the reason codes."""
    return bool(record) and (record.get('state') == 'ok'
                             or (record.get('reason') and record.get('retry_at', 0) > time.time()))


def year_range(code, until, market='TW'):
    """Highest high and lowest low of the 365 days up to `until` (not adjusted for dividends).

    FinMind first (one request); if it fails, the official monthly pages in the background.
    Returns state 'ok' with the range, or 'unavailable' with a fixed reason code. Never blocks the quote.
    """
    key = f'trade:range:{code}:{until.isoformat()}'
    cached = get(key)
    if _usable(cached):
        return cached
    token = os.getenv('FINMIND_TOKEN', '').strip()
    skip = get(key + ':finmind-skip', {}).get('until', 0) > time.time()
    if not token or skip or time.time() < get('annual:source:finmind', {}).get('next_attempt', 0):
        if not skip:
            _range_result(code, 'no_token' if not token else 'cooldown')
        return start_official_range(code, until, key, market)
    start = until - timedelta(days=364)  # 365 calendar days including both ends.
    lock = acquire_lease(key + ':lock', 15)
    if not lock:
        # Transient: another request holds the fetch. Not cached or logged.
        return {'state': 'unavailable', 'reason': 'busy'}
    try:
        cached = get(key)
        if _usable(cached):
            return cached
        if not reserve_budget('finmind:' + local_now().date().isoformat(), FINMIND_DAILY_CAP):
            result = _range_result(code, 'budget')
        else:
            result = _fetch_year_range(code, start, until, token)
        if result.get('state') == 'ok':
            put(key, result)
            return result
        put(key + ':finmind-skip', {'until': time.time() + RANGE_RETRY})
    finally:
        release_lease(key + ':lock', lock)
    return start_official_range(code, until, key, market)


OFFICIAL_SECONDS = 800  # 13 months x 2 tries x (3 s spacing + 25 s budget) fits.


def _months(start, until):
    first = start.replace(day=1)
    out = []
    while first <= until:
        out.append(first)
        first = (first + timedelta(days=32)).replace(day=1)
    return out


OFFICIAL_BACKOFF = 1800
WORKER_KEY = 'trade:range:official-worker'


class OfficialUnavailable(Exception):
    pass


def _month_rows(payload, first, start, until):
    from app.providers.taiwan_official import numeric, trading_date
    tables = payload.get('tables', [payload]) if isinstance(payload, dict) else []
    rows, recognised = {}, False
    for table in tables:
        fields = [re.sub(r'\s+', '', str(x)) for x in (table.get('fields') or [])]
        high_col = next((x for x in ('最高價', '最高') if x in fields), None)
        low_col = next((x for x in ('最低價', '最低') if x in fields), None)
        if '日期' not in fields or not high_col or not low_col:
            continue
        recognised = True
        for raw in table.get('data') or []:
            row = dict(zip(fields, raw))
            try:
                day = date.fromisoformat(trading_date(row['日期']))
            except (KeyError, ValueError, TypeError):
                raise OfficialUnavailable('bad_row') from None
            if (day.year, day.month) != (first.year, first.month):
                raise OfficialUnavailable('month_mismatch')
            raw_high, raw_low = str(row.get(high_col, '')).strip(), str(row.get(low_col, '')).strip()
            if raw_high in ('--', '---') and raw_low in ('--', '---'):
                continue  # No trade that day ("--"): nothing to count.
            high, low = numeric(raw_high), numeric(raw_low)
            if not (high and low and 0 < low <= high):
                raise OfficialUnavailable('bad_row')  # Never cache a month with a row we cannot read.
            if start <= day <= until:
                rows[day.isoformat()] = [day.isoformat(), str(high), str(low)]
    # Every month in a year window has sessions; an unrecognised or empty month means a bad page.
    if not recognised or not rows:
        raise OfficialUnavailable('bad_month')
    return list(rows.values())


def _official_request(url, params):
    """TPEx often answers slowly from Render: longer timeouts and one retry on a timeout."""
    import requests
    from app.providers.bounded_http import ResourceLimitError
    from app.providers.taiwan_official import _request
    for attempt in (1, 2):
        try:
            return _request(url, params, seconds=25, socket_timeout=(5, 20))
        except (requests.Timeout, requests.ConnectionError, ResourceLimitError) as exc:
            # Retry slowness only: a size-limit refusal is final.
            if attempt == 2 or (isinstance(exc, ResourceLimitError) and '時間預算' not in str(exc)):
                raise


def official_range_rows(code, market, start, until, request=None):
    """Daily highs and lows from the official monthly pages (TWSE STOCK_DAY / TPEx tradingStock).

    Every month must parse, or the whole range is refused. Finished months are cached for good.
    """
    request = request or _official_request
    out = []
    current = until.replace(day=1)
    for first in _months(start, until):
        cache_key = f'trade:month-hl:{market}:{code}:{first:%Y%m}'
        cached = get(cache_key) if first < current else None
        if cached is None:
            if market == 'TW':
                payload = request('https://www.twse.com.tw/exchangeReport/STOCK_DAY',
                                  {'response': 'json', 'date': first.strftime('%Y%m%d'), 'stockNo': code})
            else:
                payload = request('https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock',
                                  {'response': 'json', 'date': first.strftime('%Y/%m/%d'), 'code': code})
            month_end = until if first == current else (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
            month = _month_rows(payload, first, first, month_end)
            if first < current:
                put(cache_key, month)
        else:
            month = cached
        out += [(d, Decimal(h), Decimal(l)) for d, h, l in month if str(start) <= d <= str(until)]
    return out


def _summarise(rows, until, source):
    top = max(rows, key=lambda r: (r[1], r[0]))
    bottom = min(rows, key=lambda r: (r[2], r[0]))
    return {'state': 'ok', 'source': source, 'from': min(r[0] for r in rows), 'to': str(until), 'sessions': len(rows),
            'high': f'{top[1]:.2f}', 'high_date': top[0], 'low': f'{bottom[2]:.2f}', 'low_date': bottom[0]}


def _official_worker(code, market, until, key, owner):
    try:
        rows = official_range_rows(code, market, until - timedelta(days=364), until)
        if len(rows) >= 120 and max(r[0] for r in rows) == str(until):
            result = _summarise(rows, until, 'official')
            LOG.info('trade_year_range code=%s reason=official_ok status=%s', code, len(rows))
        else:
            result = _range_result(code, 'official_failed', len(rows))
    except Exception as exc:
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
        result = _range_result(code, 'official_failed', status if isinstance(status, int) else type(exc).__name__)
        if status in (403, 429):  # The exchange is pushing back: leave it alone for a while.
            try:
                put('trade:range:official-backoff', {'until': time.time() + OFFICIAL_BACKOFF})
            except Exception:
                LOG.warning('trade_year_range code=%s reason=backoff_write_failed', code)
    try:
        # Write only while this worker still holds the lease, so a lapsed worker never overwrites.
        if renew_lease(WORKER_KEY, owner, 5):
            put(key, result)
    finally:
        release_lease(WORKER_KEY, owner)


def _spawn(target, *args):
    import threading
    threading.Thread(target=target, args=args, daemon=True).start()


def start_official_range(code, until, key, market):
    """One background worker at a time computes a range from official pages (about 40 to 120 s)."""
    if get('trade:range:official-backoff', {}).get('until', 0) > time.time():
        return {'state': 'unavailable', 'reason': 'official_failed'}
    try:
        quick = _only_running_month_missing(code, market, until)
    except Exception:
        quick = False
    owner = acquire_lease(WORKER_KEY, OFFICIAL_SECONDS)
    if not owner:
        running = get(WORKER_KEY + ':symbol', {})
        if running.get('key') == key and running.get('until', 0) > time.time():
            return {'state': 'unavailable', 'reason': 'official_pending'}  # This stock is the one running.
        return {'state': 'unavailable', 'reason': 'official_busy'}  # Not scheduled; retry on the next open.
    import threading
    done = threading.Event()

    def run():
        try:
            _official_worker(code, market, until, key, owner)
        finally:
            done.set()

    try:
        put(WORKER_KEY + ':symbol', {'key': key, 'until': time.time() + OFFICIAL_SECONDS})
        _spawn(run)
    except Exception:
        release_lease(WORKER_KEY, owner)
        raise
    # Finished months cached: only the running month is fetched, so wait briefly and answer now.
    if quick and done.wait(INLINE_WAIT):
        result = get(key)
        if isinstance(result, dict) and result.get('state') == 'ok' and result.get('to') == str(until):
            return result
    return {'state': 'unavailable', 'reason': 'official_pending'}


INLINE_WAIT = 12


def _only_running_month_missing(code, market, until):
    current = until.replace(day=1)
    finished = [f for f in _months(until - timedelta(days=364), until) if f < current]
    return all(get(f'trade:month-hl:{market}:{code}:{f:%Y%m}') is not None for f in finished)


def _fetch_year_range(code, start, until, token):
    from app.providers.annual_free import FINMIND
    from app.providers.bounded_http import fetch_json
    try:
        payload = fetch_json(FINMIND, {'dataset': 'TaiwanStockPrice', 'data_id': code, 'start_date': str(start),
                                       'end_date': str(until)},
                             headers={'Authorization': 'Bearer ' + token}, max_bytes=262144, seconds=6)
    except Exception as exc:
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
        return _range_result(code, 'http', status if isinstance(status, int) else type(exc).__name__)
    status = payload.get('status') if isinstance(payload, dict) else None
    if status != 200 or not isinstance(payload.get('data'), list):
        return _range_result(code, 'status', status if isinstance(status, int) else None)
    rows = []
    for row in payload['data']:
        if not isinstance(row, dict) or str(row.get('stock_id')) != code:
            continue
        high, low = _price(row.get('max')), _price(row.get('min'))
        try:
            day = date.fromisoformat(str(row.get('date', '')))
        except ValueError:
            continue
        if high and low and low <= high and start <= day <= until:
            rows.append((day.isoformat(), high, low))  # Canonical text only, safe to log.
    if len(rows) < 120:  # Need most of the year.
        return _range_result(code, 'short', len(rows))
    if max(r[0] for r in rows) != str(until):
        return _range_result(code, 'not_latest', max(r[0] for r in rows))
    return _summarise(rows, until, 'finmind')


def session_close(day):
    """Epoch seconds of 13:30 Taipei on the target session; triggers end there."""
    return datetime.combine(date.fromisoformat(day), clock_time(*MARKET_CLOSE),
                            tzinfo=ZoneInfo('Asia/Taipei')).timestamp()


def _max_notional():
    raw = config()['max_notional']
    if not raw:
        if live_orders_on():
            raise HTTPException(503, LIMITS_MISSING)  # No limit, no real order (owner, 2026-12-18).
        raw = SAVE_ONLY_MAX_NOTIONAL
    try:
        value = Decimal(raw)
    except ArithmeticError:
        value = Decimal('0')
    if not value.is_finite() or value <= 0:
        raise HTTPException(503, '下單上限設定錯誤')
    return value


@router.post('/session')
async def session(request: Request):
    ensure_ready()
    data = await body_json(request)
    token = data.get('id_token')
    if not isinstance(token, str) or not 20 <= len(token) <= 4096:
        raise HTTPException(400, '格式錯誤')
    minute = str(int(time.time() // 60))
    host = request.client.host if request.client else 'unknown'
    if not reserve_budget(f'trade:session-rate:{digest(host)}:{minute}', SESSIONS_PER_MINUTE) \
            or not reserve_budget('trade:session-rate:all:' + minute, SESSIONS_PER_MINUTE_ALL):
        raise HTTPException(429, '開啟太頻繁，請稍後再試')
    try:
        profile = await asyncio.to_thread(verify_line_id_token, token)
    except Exception:
        raise HTTPException(502, 'LINE驗證暫未完成，請重新開啟')  # Never log the token.
    owner = config()['owner']
    check_profile(profile, owner)
    value = secrets.token_urlsafe(32)
    put('trade:session:' + digest(value), {'owner': owner, 'expires': time.time() + SESSION_SECONDS})
    return {'session': value, 'expires_in': SESSION_SECONDS}


@router.get('/quote/{code}')
def quote(code: str, authorization: str = Header(default='')):
    owner_from(authorization)
    reference, data = lookup(code)
    down, up = oi.price_band(reference)
    _, previous = sessions(local_now())
    market = 'TWO' if str(data.get('symbol', '')).endswith('.TWO') else 'TW'
    span = year_range(reference.symbol, previous, market)
    ok = span.get('state') == 'ok'
    live = live_quote(reference.symbol, market)
    state = live_state(live)
    return {'live': live, 'live_state': state, 'live_note': LIVE_NOTES.get(state), 'market': market, 'version': os.getenv('RENDER_GIT_COMMIT', '')[:7],'year_range': {k: span[k] for k in ('high', 'high_date', 'low', 'low_date', 'from', 'to')} if ok else None,
            'year_range_note': None if ok else RANGE_REASONS.get(span.get('reason'), '暫無資料'),
            'year_range_pending': span.get('reason') in ('official_pending', 'official_busy'),
            'code': reference.symbol, 'name': data.get('name', ''), 'price': data.get('price'),
            'date': data.get('date'), 'realtime': False, 'reference_close': f'{reference.close:.2f}',
            'band': [f'{down:.2f}', f'{up:.2f}']}


@router.get('/live/{code}')
def live(code: str, market: str = 'TW', authorization: str = Header(default='')):
    """Live price only, for the card's 5-second refresh (no lookup, no range)."""
    owner_from(authorization)
    if not re.fullmatch(r'[0-9]{4,6}[A-Z]?', code) or market not in ('TW', 'TWO'):
        raise HTTPException(400, '格式錯誤')
    quote_now = live_quote(code, market)
    state = live_state(quote_now)
    return {'live': quote_now, 'live_state': state, 'live_note': LIVE_NOTES.get(state)}


FORM_FIELDS = ('symbol', 'buy_price', 'sell_price', 'sell_gain_pct', 'quantity_mode', 'quantity')


def _form_fields(data):
    return {key: '' if data.get(key) is None else str(data[key])[:32] for key in FORM_FIELDS}


def _max_shares():
    if not config()['max_shares']:
        raise HTTPException(503, LIMITS_MISSING)
    try:
        value = int(config()['max_shares'])
    except ValueError:
        value = 0
    if value <= 0:
        raise HTTPException(503, '下單上限設定錯誤')
    return value


def _build(data):
    reference, quote = lookup(data.get('symbol'))
    try:
        intent = oi.build(data, reference, max_notional=_max_notional())
    except oi.IntentRejected as exc:
        raise HTTPException(422, exc.code)
    # The executor checks each leg against the per-order share cap; refuse here what it would refuse.
    cap = _max_shares() if live_orders_on() else None  # Checked even for a one-leg order.
    if cap is not None and any(leg['shares'] > cap for leg in intent['legs']):
        raise HTTPException(422, 'over_shares_per_order')
    # Market for the broker's quote (watchlist); fingerprinted, so it is bound to the confirmation.
    intent['market'] = 'TWO' if str((quote or {}).get('symbol', '')).upper().endswith('.TWO') else 'TW'
    # The execution mode is part of what the owner confirms: a card previewed as "save only"
    # can never be confirmed as a real order after the switch flips (the fingerprint changes).
    intent['execution'] = 'live_v1' if live_orders_on() else 'save_only'
    if intent['execution'] == 'live_v1':
        # The buy rule the card text promised, signed with the order: a later rule change
        # never applies to an order confirmed under an older one (see live_executor.buy_rule).
        intent['buy_rule'] = oi.DEFAULT_BUY_RULE
    return intent


@router.post('/preview')
async def preview(request: Request, authorization: str = Header(default='')):
    owner = owner_from(authorization)
    data = await body_json(request)
    intent = _build(data)
    # The page shows the mode it was opened in; a page opened in another mode must be reopened,
    # so what the owner reads is always what the server will do.
    if data.get('execution') != intent['execution']:
        raise HTTPException(409, '下單模式已變更，請關閉卡片重新開啟')
    # A live card names the buy rule its text describes. A page loaded before a rule change
    # (old text, old script) must be reopened; it can never confirm a rule it did not show.
    if intent['execution'] == 'live_v1' and data.get('buy_rule') != intent['buy_rule']:
        raise HTTPException(409, '買進規則已更新，請關閉卡片重新開啟')
    # A page loaded before gain-only orders existed would describe one as 「賣出價 null」.
    if intent['sell_price'] is None and data.get('gain_only_text') is not True:
        raise HTTPException(409, '卡片已更新，請關閉卡片重新開啟')
    # Likewise a page that cannot say 「先等待」 must not confirm an order that will not be sent yet.
    if intent['buy_waits'] and data.get('buy_waits_text') is not True:
        raise HTTPException(409, '卡片已更新，請關閉卡片重新開啟')
    nonce = secrets.token_urlsafe(32)
    record = {'owner': owner, 'form': _form_fields(data), 'intent': intent, 'fingerprint': oi.fingerprint(intent),
              'expires': time.time() + CONFIRM_SECONDS}
    same_open = _same_symbol_open(owner, intent) if intent['execution'] == 'live_v1' else []
    if intent['execution'] == 'live_v1':
        record['seen'] = sorted(o['id'] for o in same_open or [])  # What the owner was shown.
        record['mac'] = _confirm_mac(digest(nonce), record)  # A database writer cannot swap what was shown.
    put('trade:confirm:' + digest(nonce), record)
    return {'intent': intent, 'confirm': nonce, 'expires_in': CONFIRM_SECONDS,
            'same_symbol_open': same_open}


def _same_symbol_open(owner, intent):
    """Unfinished orders on the same stock, so a card sent twice by mistake is seen before the PIN.
    Shown only: confirming is still a separate order. None when the ledger cannot be read."""
    from app.trading import live_ledger
    try:
        out = []
        today = local_now().date().isoformat()
        # A frozen order is out of the system's hands, but today's order may still be at the broker.
        resting = {o.intent_id for o in live_ledger.orders_on(today)
                   if o.state in live_ledger.OPEN_ORDER_STATES and o.filled < o.shares}
        for row in live_ledger.owner_intents(owner, limit=200):
            if row.state in live_ledger.LIVE_STATES or (row.state == 'frozen' and row.id in resting):
                other = json.loads(row.payload)
                if other.get('symbol') == intent['symbol']:
                    out.append({'id': row.id[:8], 'buy_price': other.get('buy_price'), 'shares': other.get('shares'),
                                'bought': row.bought, 'sold': row.sold,
                                'same': all(other.get(k) == intent.get(k) for k in
                                            ('buy_price', 'sell_price', 'sell_gain_pct', 'shares'))})
        return out
    except Exception:
        return None


def reserve_pin_attempt(owner):
    """Atomically take one of PIN_FAILURES slots for PIN_WINDOW seconds (a rolling window).

    The slot is taken before the PIN is checked, so parallel guesses cannot pass
    the limit. A correct PIN gives its slot back; a wrong one keeps it until it expires.
    """
    for i in range(PIN_FAILURES):
        key = f'trade:pin-attempt:{digest(owner)}:{i}'
        token = acquire_lease(key, PIN_WINDOW)
        if token:
            return key, token
    return None


@router.post('/intents')
async def create_intent(request: Request, authorization: str = Header(default='')):
    owner = owner_from(authorization)
    data = await body_json(request)
    nonce, pin = data.get('confirm'), data.get('pin')
    if not isinstance(nonce, str) or not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', nonce) \
            or not isinstance(pin, str) or not re.fullmatch(r'[0-9]{6,12}', pin):
        raise HTTPException(400, '格式錯誤')
    slot = reserve_pin_attempt(owner)
    if slot is None:
        raise HTTPException(429, '下單密碼錯誤次數過多，請15分鐘後再試')
    if not await asyncio.to_thread(pin_matches, pin, config()['pin_hash']):
        raise HTTPException(403, '下單密碼錯誤')  # The slot stays taken for PIN_WINDOW.
    release_lease(*slot)
    record = get('trade:confirm:' + digest(nonce), {})
    intent_id = digest(nonce)[:20]
    done = _already_armed(intent_id, owner, record)
    if done is not None:
        return done  # A retry of a confirmation that already armed: answer from the ledger, create nothing.
    if record.get('owner') != owner or record.get('expires', 0) < time.time() \
            or record.get('fingerprint') != oi.fingerprint(record.get('intent') or {}):
        raise HTTPException(410, '確認已過期，請重新預覽')
    from app.trading.live_ledger import same_mac
    if (record.get('intent') or {}).get('execution') == 'live_v1' and not same_mac(
            record.get('mac'), _confirm_mac(digest(nonce), record)):
        raise HTTPException(410, '確認已過期，請重新預覽')
    # Rebuild from the same form with today's session and reference: a new session,
    # a changed close or a changed cap all invalidate the confirmation.
    try:
        current = _build(record.get('form') or {})
    except HTTPException as exc:
        if exc.status_code == 503:
            raise  # A settings problem (e.g. limits not set) says so, and arms nothing.
        raise HTTPException(410, '行情或交易日已變動，請重新預覽')
    if oi.fingerprint(current) != record['fingerprint']:
        raise HTTPException(410, '行情或交易日已變動，請重新預覽')
    stored = {'id': intent_id, 'owner': owner, 'status': 'pending_review',
              'intent': record['intent'], 'fingerprint': record['fingerprint'], 'created_at': time.time(),
              'valid_session': record['intent']['session'], 'expires_at': session_close(record['intent']['session'])}
    live = record['intent'].get('execution') == 'live_v1'
    if live:
        # The signed ledger row is the one authoritative record (the executor reads only the
        # ledger); a retried confirmation finds the same row and creates nothing.
        from app.trading import live_ledger
        stored['status'] = 'armed'
        # One confirmation at a time, and nothing new on this stock since the preview: two cards
        # opened side by side can no longer both be confirmed without the second one saying so.
        lock_key = 'trade:confirm-lock:' + digest(owner)
        lock = acquire_lease(lock_key, CONFIRM_LOCK_SECONDS)
        if not lock:
            raise HTTPException(409, '另一筆下單正在確認，請稍後再按一次')
        try:
            now_open = _same_symbol_open(owner, record['intent'])
            if now_open is None:
                raise HTTPException(503, '讀不到現有委託，沒有下單，請稍後再試')
            if {o['id'] for o in now_open} - set(record.get('seen') or []) - {intent_id[:8]}:
                raise HTTPException(409, '預覽後又多了同一檔股票的下單，這筆沒有送出。請重新預覽確認')
            created = live_ledger.create_intent(os.environ['TRADE_SIGNING_KEY'], intent_id, owner, record['intent'])
        finally:
            release_lease(lock_key, lock)
        if not created:
            done = _already_armed(intent_id, owner, record)
            if done is None:
                raise HTTPException(409, '確認碼已使用')
            return done
        # The order is armed now. Waking the executor and the display copy are best effort:
        # trade-wake.yml also has a daily schedule as a backstop, and the ledger is what counts.
        for step in (wake_executor, lambda: claim('trade:intent:' + intent_id, stored)):
            try:
                step()
            except Exception:
                LOG.warning('trade intent follow-up failed step=%s', getattr(step, '__name__', 'claim'))
    elif not claim('trade:intent:' + intent_id, stored) and \
            get('trade:intent:' + intent_id, {}).get('fingerprint') != record['fingerprint']:
        raise HTTPException(409, '確認碼已使用')
    # Orders are sent later by the SPARK executor, never by this request.
    return {'id': intent_id, 'status': 'armed' if live else 'pending_review', 'sent_to_broker': False,
            'execution_status': 'scheduled' if live else 'saved_only', 'session': record['intent']['session']}


def _confirm_mac(nonce_digest, record):
    from app.trading import live_ledger
    fields = {'n': nonce_digest, 'owner': record.get('owner'), 'form': record.get('form'),
              'intent': record.get('intent'), 'fingerprint': record.get('fingerprint'),
              'expires': repr(record.get('expires')), 'seen': record.get('seen')}
    try:
        key = live_ledger.current_key()
    except RuntimeError:
        raise HTTPException(503, '下單設定不完整')
    return hmac.new(key.encode(), ('confirm' + live_ledger.canonical(fields)).encode(), hashlib.sha256).hexdigest()


def _already_armed(intent_id, owner, record):
    """The answer for a confirmation whose signed ledger row already exists, else None.

    Read from the ledger row itself (signature checked), with its current state."""
    if not os.environ.get('TRADE_SIGNING_KEY'):
        return None
    from app.trading import live_ledger
    row = live_ledger.get_intent(intent_id)
    if row is None:
        return None
    if row.owner != owner or not live_ledger.verify(live_ledger.current_key(), row):
        raise HTTPException(409, '確認碼已使用')
    if not live_ledger.intact(row) or live_ledger.manifest_problem():
        raise HTTPException(409, '下單紀錄需要人工確認，請傳「查單」或到元大 App 確認')
    payload = json.loads(row.payload)
    scheduled = row.state in ('armed', 'active', 'holding')
    return {'id': intent_id, 'status': row.state, 'sent_to_broker': False,
            'execution_status': 'scheduled' if scheduled else 'ended', 'session': payload['session']}


def wake_executor():
    """Start trade-wake.yml, which starts the SPARK executor at 08:40 of the order's session."""
    from app.services import spark_live
    token = os.getenv('GITHUB_DISPATCH_TOKEN', '').strip()
    spark_live._spawn(spark_live._dispatch, token, os.getenv('GITHUB_DISPATCH_REPO') or 'lungDa/Stock-research-robot',
                      'trade-wake.yml')


@router.get('/form', response_class=HTMLResponse)
def form():
    ensure_ready()
    nonce = secrets.token_urlsafe(18)
    # ready() already limits LIFF_ID to [0-9A-Za-z-]; escaping '<' keeps the JSON inert in <script> anyway.
    liff_id = json.dumps(config()['liff_id']).replace('<', '\\u003c')
    live = live_orders_on()
    note = ('正式下單：確認後會在指定交易日開盤後由系統向元大送出限價買單，沒買到的股數每天續掛；買到的隔一個交易日起每天掛賣單。'
            if live else '測試階段：這張卡片只儲存下單條件，還沒接上元大自動送單，元大帳戶不會出現委託或成交。')
    page = (FORM_HTML.replace('__LIFF_ID__', liff_id).replace('__NONCE__', nonce)
            .replace('__LIVE__', 'true' if live else 'false').replace('__NOTE__', note)
            .replace('__CONFIRM__', '確認下單' if live else '確認儲存（不會送單）'))
    return HTMLResponse(page, headers={
        'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': f"default-src 'none'; script-src 'nonce-{nonce}' https://static.line-scdn.net; "
                                   "connect-src 'self' https://*.line.me https://*.line-apps.com; "
                                   "style-src 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; "
                                   "base-uri 'none'; form-action 'none'"})


FORM_HTML = r"""<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>下單</title>
<style>
body{font-family:system-ui,sans-serif;margin:0;padding:16px;background:#f6f7f9;color:#1d2330}
.card{background:#fff;border-radius:14px;padding:16px;box-shadow:0 1px 4px rgba(0,0,0,.08);max-width:420px;margin:auto}
label{display:block;font-size:13px;color:#5b6270;margin:12px 0 4px}
input,select{width:100%;box-sizing:border-box;font-size:17px;padding:10px;border:1px solid #d4d8df;border-radius:10px}
.row{display:flex;gap:8px}.row>*{flex:1}
.quote{margin-top:8px;font-size:14px;color:#5b6270}.price{font-size:26px;font-weight:600;color:#1d2330}
button{width:100%;margin-top:16px;font-size:17px;padding:12px;border:0;border-radius:10px;background:#06c755;color:#fff}
button:disabled{background:#b8c0cc}.err{color:#c62828;font-size:14px;margin-top:8px;min-height:18px}
.note{background:#fff4e5;color:#8a4b00;border-radius:10px;padding:10px;font-size:14px;margin-bottom:4px}
.sum{background:#f1f8f4;border-radius:10px;padding:10px;font-size:14px;margin-top:12px;display:none}
</style></head><body><div class="card">
<div class="note" id="note">__NOTE__</div>
<label for="code">股票代號</label><input id="code" inputmode="numeric" maxlength="7" placeholder="例如 2330" autocomplete="off">
<div class="quote" id="quote">輸入代號後顯示股價</div>
<div class="row"><div><label for="buy">下限買入價</label><input id="buy" inputmode="decimal"></div>
<div><label for="sell">上限賣出價</label><input id="sell" inputmode="decimal" placeholder="可只填漲幅"></div></div>
<label for="gain">或漲幅達（%，與賣出價至少填一個）</label><input id="gain" inputmode="decimal" maxlength="5" placeholder="例如 3">
<div class="row"><div><label for="mode">數量單位</label><select id="mode"><option value="shares">股數</option><option value="amount">金額（元）</option></select></div>
<div><label for="qty">數量</label><input id="qty" inputmode="numeric"></div></div>
<button id="preview" disabled>預覽</button>
<div class="sum" id="sum"></div>
<div id="pinbox" style="display:none"><label for="pin">下單密碼</label><input id="pin" type="password" inputmode="numeric" maxlength="12" autocomplete="off">
<button id="confirm">__CONFIRM__</button></div>
<div class="err" id="err"></div>
</div>
<script nonce="__NONCE__" src="https://static.line-scdn.net/liff/edge/2/sdk.js"></script>
<script nonce="__NONCE__">
const LIFF_ID=__LIFF_ID__;const LIVE=__LIVE__;let session="",confirmToken="",waits=false;
// The buy rule this page's texts describe. Change it together with those texts, never alone.
const BUY_RULE="until_filled";
const $=id=>document.getElementById(id);
const err=t=>{$("err").textContent=t||""};
const CODES={sell_target_missing:"請填上限賣出價或漲幅，至少填一個",sell_must_exceed_buy:"賣出價要高於買入價",sell_outside_band:"賣出價超出漲跌停範圍",invalid_gain_pct:"漲幅請填0.01到20之間的數字",off_tick_grid:"價格不符合升降單位",buy_above_band:"買入價高於漲停價，請確認價格",
 invalid_price:"價格格式錯誤",quantity_too_small:"數量太少，換算不到1股",invalid_quantity:"數量格式錯誤",invalid_amount:"金額格式錯誤",
 over_notional_per_order:"超過單筆金額上限",over_shares_per_order:"超過單筆股數上限",invalid_symbol:"股票代號錯誤",unsupported_instrument:"不支援這類商品"};
async function api(path,opt={}){opt.headers=Object.assign({"Content-Type":"application/json"},opt.headers||{});
 if(session)opt.headers.Authorization="Bearer "+session;
 // Reads time out (headers and body): 45 s for a full quote, which may compute on a cache miss, less for the live loop.
 // Order writes never time out here, so a slow confirm is not retried blindly.
 const read=!opt.method||opt.method==="GET",ms=opt.timeout||45000;delete opt.timeout;
 const ac=new AbortController(),t=read?setTimeout(()=>ac.abort(),ms):0;if(read)opt.signal=ac.signal;
 let r,d={},bad=false;try{r=await fetch(path,opt);try{d=await r.json()}catch(e){bad=true}}catch(x){throw new Error("連線逾時，請稍後再試")}finally{clearTimeout(t)}
 if(r.ok&&bad){const e=new Error("暫時無法處理");e.status=502;throw e}
 if(!r.ok){const e=new Error(r.status===401?"登入已逾時，請重開卡片":(CODES[d.detail]||d.detail||"暫時無法處理"));e.status=r.status;throw e}return d}
async function start(){try{await liff.init({liffId:LIFF_ID});if(!liff.isLoggedIn()){liff.login();return}
 const d=await api("/trade/session",{method:"POST",body:JSON.stringify({id_token:liff.getIDToken()})});session=d.session;$("preview").disabled=false;if($("code").value.trim())loadQuote()}
 catch(e){err(e.message)}}
let timer,poll,liveT,rangeEl,quoteSeq=0,codeSeq=0,previewSeq=0,polls=0;const MAX_POLLS=56;
function again(cs,c){if(polls>=MAX_POLLS)return false;polls++;poll=setTimeout(()=>{if(cs===codeSeq&&$("code").value.trim()===c)loadQuote(true)},15000);return true}
function paint(q,p,m,live,note){p.textContent=live?live.price:Number(q.price).toFixed(2);
 m.textContent=(live?("即時 "+live.time+(live.basis==="bid"?"（委買價）":"")+(live.high?"｜今日高 "+live.high+" 低 "+live.low:"")):("收盤 "+q.date+"（"+(note||"目前無即時價")+"）"))+"｜參考價 "+q.reference_close+"｜漲停 "+q.band[1]+"｜跌停 "+q.band[0]}
// Live price only (light request) every 5 s while the watcher runs or starts; stops on 401 or after 5 failures in a row.
function liveLoop(cs,c,q,p,m,fails){clearTimeout(liveT);liveT=setTimeout(async()=>{if(cs!==codeSeq||$("code").value.trim()!==c)return;
 try{const d=await api("/trade/live/"+encodeURIComponent(q.code)+"?market="+encodeURIComponent(q.market),{timeout:8000});if(cs!==codeSeq||!p.isConnected)return;
  paint(q,p,m,d.live,d.live_note);if(d.live_state==="live"||d.live_state==="starting")liveLoop(cs,c,q,p,m,0)}
 catch(e){if(cs!==codeSeq||!p.isConnected)return;paint(q,p,m,null,e.status===401?"登入已逾時，請重開卡片":"即時價更新中斷");if(e.status!==401&&fails<5)liveLoop(cs,c,q,p,m,fails+1)}},5000)}
function resetPreview(){previewSeq++;confirmToken="";$("pin").value="";$("pinbox").style.display="none";$("sum").style.display="none"}
for(const id of ["code","buy","sell","gain","mode","qty"]){$(id).addEventListener("input",resetPreview);$(id).addEventListener("change",resetPreview)}
$("code").addEventListener("input",()=>{clearTimeout(timer);clearTimeout(poll);clearTimeout(liveT);quoteSeq++;codeSeq++;timer=setTimeout(loadQuote,400)});
// The live loop and the 1-year-range reload run independently; a failed range reload keeps the live loop going.
async function loadQuote(isAgain){clearTimeout(poll);if(isAgain!==true){polls=0;codeSeq++;clearTimeout(liveT)}const seq=++quoteSeq,cs=codeSeq,c=$("code").value.trim();
 if(!session){$("quote").textContent="驗證中，請稍候";return}
 if(!/^[0-9]{4,6}[A-Za-z]?$/.test(c)){$("quote").textContent="輸入代號後顯示股價";return}
 try{const q=await api("/trade/quote/"+encodeURIComponent(c));if(seq!==quoteSeq)return;$("quote").textContent="";
  const n=document.createElement("div");n.textContent=q.name+"（"+q.code+"）";const p=document.createElement("div");p.className="price";
  const m=document.createElement("div");paint(q,p,m,q.live,q.live_note);const y=document.createElement("div");
  // While the 1-year range is computing, reload the whole quote every 15 s (capped). The live price has its own loop.
  const waiting=q.year_range_pending&&!again(cs,c)?"計算比預期久，請稍後重開卡片":null;
  clearTimeout(liveT);if(q.live_state==="live"||q.live_state==="starting")liveLoop(cs,c,q,p,m,0);
  y.textContent=q.year_range?("近1年（未還原權息）最高 "+q.year_range.high+"（"+q.year_range.high_date+"）｜最低 "+q.year_range.low+"（"+q.year_range.low_date+"）"):"近1年高低價暫無資料（"+(waiting||q.year_range_note||"原因不明")+"）";
  const v=document.createElement("div");v.style.cssText="font-size:11px;color:#9aa1ad;margin-top:4px";v.textContent="版本 "+(q.version||"-");
  rangeEl=y;$("quote").append(n,p,m,y,v)}
 catch(e){if(seq!==quoteSeq)return;
  // A failed range reload never removes the live price: retry, or once retries run out only update the range line.
  if(isAgain&&e.status!==401){if(!again(cs,c)&&rangeEl&&rangeEl.isConnected)rangeEl.textContent="近1年高低價暫無資料（計算比預期久，請稍後重開卡片）";return}
  clearTimeout(liveT);$("quote").textContent=e.message}}
$("preview").addEventListener("click",async()=>{err("");resetPreview();const seq=previewSeq;
 try{const d=await api("/trade/preview",{method:"POST",body:JSON.stringify({symbol:$("code").value.trim(),buy_price:$("buy").value.trim(),
  sell_price:$("sell").value.trim(),sell_gain_pct:$("gain").value.trim(),quantity_mode:$("mode").value,quantity:$("qty").value.trim(),
  execution:LIVE?"live_v1":"save_only",buy_rule:LIVE?BUY_RULE:undefined,gain_only_text:true,buy_waits_text:true})});if(seq!==previewSeq)return;
  const i=d.intent;if(i.execution!==(LIVE?"live_v1":"save_only")){err("下單模式已變更，請關閉卡片重新開啟");return}
  if(LIVE&&i.buy_rule!==BUY_RULE){err("買進規則已更新，請關閉卡片重新開啟");return}
  confirmToken=d.confirm;waits=i.buy_waits===true;
  const wait=waits?`注意：買入價 ${i.buy_price} 低於跌停價 ${i.band[0]}（${i.session}），目前不會送出買單。${LIVE?"系統每個交易日檢查一次，還不在當日漲跌停內就不送單並用 LINE 通知，進入範圍才掛買單。":""}`:"";
  const legs=i.legs.map(l=>(l.board==="regular"?"一般盤 ":"盤中零股 ")+l.shares+" 股").join("、");
  const open=d.same_symbol_open,dup=open===null?"注意：讀不到現有委託，請先傳「查單」確認沒有重複。":open&&open.length?`注意：${i.symbol} 已有 ${open.length} 筆未結束的下單（${open.map(o=>`${o.id} 買 ${o.buy_price}、${o.shares} 股，已買 ${o.bought}、已賣 ${o.sold}${o.same?"，價格與股數相同":""}`).join("；")}），確認後會新增一筆獨立的下單。`:"";
  $("sum").textContent=`${dup}${wait}儲存的條件：${i.symbol} 買進價 ${i.buy_price}，${i.shares} 股（約 ${Number(i.notional).toLocaleString()} 元，${legs}）；${[i.sell_price&&`賣出價 ${i.sell_price}`,i.sell_gain_pct&&`比成交均價漲 ${i.sell_gain_pct}% 賣出（以 ${i.buy_price} 成交約 ${i.gain_target_at_buy}）`].filter(Boolean).join("，或")}；${LIVE?`${waits?"買入價進入當日漲跌停的交易日，":i.session+" 起每個交易日"}開盤掛限價買單，沒買到的股數隔天續掛，直到買滿；買到的股數隔一個交易日起每天掛限價賣單，直到賣完。買賣都可以傳「取消 編號」停止。`:`適用 ${i.session}。測試階段只儲存條件，不會自動送單。`}`;
  $("sum").style.display="block";$("pinbox").style.display="block"}catch(e){if(seq===previewSeq)err(e.message)}});
const FIELDS=["code","buy","sell","gain","mode","qty","preview","confirm"];
function lock(on){for(const id of FIELDS)$(id).disabled=on}
$("confirm").addEventListener("click",async()=>{err("");const token=confirmToken,waiting=waits,pin=$("pin").value;$("pin").value="";
 if(!token){err("請先預覽");return}lock(true);  // No edits or new previews until this answer is in.
 try{const d=await api("/trade/intents",{method:"POST",body:JSON.stringify({confirm:token,pin:pin})});
  confirmToken="";$("sum").textContent=d.execution_status==="scheduled"?waiting?"已排定（編號 "+d.id.slice(0,8)+"）：買入價低於跌停價，目前不會送出買單。"+d.session+" 起每個交易日檢查，進入當日漲跌停範圍才掛買單；沒掛的日子會用 LINE 通知。不想等了請傳「取消 編號」。":"已排定（編號 "+d.id.slice(0,8)+"）："+d.session+" 開盤後由系統送出買單（開盤前確認的在 09:00 送出；當天最晚 13:20 前補掛），沒成交的股數每個交易日續掛，直到買滿或傳「取消 編號」，送出與成交都會用 LINE 通知。":d.execution_status==="ended"?"這筆下單（編號 "+d.id.slice(0,8)+"）已結束或已取消，傳「查單」看狀態。":"已儲存下單條件（編號 "+d.id+"）。不會自動送單，元大帳戶不會有這筆委託。";$("pinbox").style.display="none"}
 catch(e){err(e.message)}finally{lock(false)}});
start();
</script></body></html>"""
