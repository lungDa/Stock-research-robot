"""Official listed/OTC company registries for conservative stock classification.

Registry membership is evidence of a company, not proof that a downloaded
universe covers every security. Unknown codes remain UNKNOWN.
"""
import re
import time
import requests
from app.db import get, put
from app.providers.bounded_http import ResourceLimitError, fetch_json

ENDPOINTS = {
    'TW': 'https://openapi.twse.com.tw/v1/opendata/t187ap03_L',
    'TWO': 'https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O',
}
CODE = re.compile(r'^\d{4}$')
CODE_FIELDS = ('公司代號', '公司代碼', 'CompanyCode', 'SecuritiesCompanyCode')
NAME_FIELDS = ('公司名稱', '公司簡稱', 'CompanyName', 'CompanyShortName')
FRESH_SECONDS = 86400
# Same window the universe audit accepts (CLASSIFICATION_TTL); an older
# registry must not be presented as usable.
STALE_OK_SECONDS = 8 * 86400
# TPEx sometimes pauses >2 s before the first byte; 18 s total per attempt,
# 3 attempts plus backoff stays inside the workflow step's 2-minute limit.
SOCKET_TIMEOUT = (4, 8)
ATTEMPTS = 3
BACKOFF_SECONDS = (2, 5)
# No new attempt starts after this many seconds of one market's refresh, so
# both markets together stay well inside the workflow step limit.
MARKET_BUDGET_SECONDS = 75


class IncompleteRegistry(ValueError):
    pass


TRANSIENT = (requests.Timeout, requests.ConnectionError, ResourceLimitError,
             IncompleteRegistry, TimeoutError, ConnectionError)


def parse_companies(payload):
    if not isinstance(payload, list) or not payload:
        raise ValueError('官方公司名錄格式異常')
    found = {}
    recognized = False
    for row in payload:
        if not isinstance(row, dict):
            raise ValueError('公司名錄包含無效資料列')
        keys = set(row)
        if any(field in keys for field in CODE_FIELDS):
            recognized = True
        code = next((str(row[key]).strip() for key in CODE_FIELDS
                     if row.get(key) not in (None, '')), '')
        if not CODE.fullmatch(code):
            continue
        name = next((str(row[key]).strip() for key in NAME_FIELDS
                     if row.get(key) not in (None, '')), '')
        if code in found and found[code]['name'] != name:
            raise ValueError('官方公司名錄代號衝突')
        found[code] = {'kind': 'STOCK', 'name': name}
    if not recognized or not found:
        raise ValueError('官方公司名錄缺少可辨識的公司代號')
    return found


def _transient(exc):
    if isinstance(exc, requests.HTTPError):
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
        return status is None or status == 429 or status >= 500
    return isinstance(exc, TRANSIENT)


def _download(market, fetcher, sleep, clock=time.monotonic):
    started = clock()
    for attempt in range(ATTEMPTS):
        try:
            payload = fetcher(ENDPOINTS[market], max_bytes=8 * 1024 * 1024, seconds=18,
                              array=True, socket_timeout=SOCKET_TIMEOUT)
            if not isinstance(payload, dict) or payload.get('complete') is not True:
                raise IncompleteRegistry('官方公司名錄下載不完整，不得覆寫有效快取')
            return parse_companies(payload.get('records'))
        except Exception as exc:
            wait = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
            if (attempt + 1 >= ATTEMPTS or not _transient(exc)
                    or clock() - started + wait >= MARKET_BUDGET_SECONDS):
                raise
            sleep(wait)


def usable_cache(market, now, old=None):
    """Return the age of a still-acceptable cached registry, else None."""
    old = get('official:catalog:' + market, {}) if old is None else old
    if (isinstance(old, dict) and old.get('source') == ENDPOINTS[market]
            and old.get('scope') == 'OFFICIAL_COMPANY_REGISTRY'
            and type(old.get('at')) in (int, float)
            and 0 <= now - old['at'] <= STALE_OK_SECONDS
            and isinstance(old.get('data'), dict) and old['data']):
        return now - old['at']
    return None


def refresh(market, now=None, fetcher=fetch_json, sleep=time.sleep):
    if market not in ENDPOINTS:
        raise ValueError('未知市場')
    now = time.time() if now is None else now
    key = 'official:catalog:' + market
    old = get(key, {})
    if isinstance(old, dict) and old.get('source') == ENDPOINTS[market] and type(old.get('at')) in (int, float) and 0 <= now - old['at'] < FRESH_SECONDS:
        return {'market': market, 'status': 'cached', 'count': len(old.get('data', {}))}
    try:
        data = _download(market, fetcher, sleep)
    except Exception as exc:
        # Preserve last successful catalog even when the error-log DB write fails.
        try:
            put('v26:catalog:error:' + market, {'at': now, 'error': type(exc).__name__})
        except Exception:
            pass
        raise
    put(key, {'at': now, 'source': ENDPOINTS[market], 'data': data,
              'scope': 'OFFICIAL_COMPANY_REGISTRY', 'complete': False})
    return {'market': market, 'status': 'updated', 'count': len(data)}


def run(now=None, refresher=refresh):
    """Refresh each market independently.

    A failed download only blocks the run when that market has no registry the
    universe audit would still accept; otherwise the previous registry stays in
    use and the result says so (status 'stale_cache').
    """
    now = time.time() if now is None else now
    results = []
    for market in ('TW', 'TWO'):
        try:
            results.append(refresher(market, now=now))
        except Exception as exc:
            item = {'market': market, 'error': type(exc).__name__}
            try:
                age = usable_cache(market, now)
            except Exception:
                age = None
            if age is None:
                item['status'] = 'failed'
            else:
                item.update(status='stale_cache', age_hours=round(age / 3600, 1))
            results.append(item)
    for item in results:
        if item['status'] == 'stale_cache':
            print('::warning::%s 公司名錄下載失敗（%s），沿用 %.1f 小時前的快取'
                  % (item['market'], item['error'], item['age_hours']))
    if any(item['status'] == 'failed' for item in results):
        raise RuntimeError('Official company registry refresh failed: ' + repr(results))
    return results


if __name__ == '__main__':
    from app.db import init_db
    init_db()
    print(run())
