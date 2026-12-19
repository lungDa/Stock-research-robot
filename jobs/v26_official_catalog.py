"""Official listed/OTC company registries for conservative stock classification.

Registry membership is evidence of a company, not proof that a downloaded
universe covers every security. Unknown codes remain UNKNOWN.

A slow or failing registry download must not stop the financial backfill:
each market retries within a hard time limit, and if it still fails the last
registry the universe audit accepts (<= 8 days old) stays in use.
"""
import re
import threading
import time
import requests

from app.services import source_health
from app.db import get_many, put_many
from app.providers.bounded_http import (TPEX_BACKGROUND_TIMEOUT, MalformedJSONError, NoRecordsError,
                                         ResourceLimitError, fetch_json)
from app.services.market_coverage import REGISTRY_MAX_AGE, REGISTRY_SOURCES, registry

ENDPOINTS = {
    'TW': 'https://openapi.twse.com.tw/v1/opendata/t187ap03_L',
    'TWO': 'https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O',
}
assert ENDPOINTS == REGISTRY_SOURCES
CODE = re.compile(r'^\d{4}$')
CODE_FIELDS = ('公司代號', '公司代碼', 'CompanyCode', 'SecuritiesCompanyCode')
NAME_FIELDS = ('公司名稱', '公司簡稱', 'CompanyName', 'CompanyShortName')
FRESH_SECONDS = 86400
# One market may not start an attempt or keep waiting past this (hard cap via
# a daemon thread); two markets (~2 min) plus bounded DB reads/writes
# stay inside the 4-minute workflow step.
MARKET_BUDGET_SECONDS = 60
ATTEMPT_SECONDS = 18
# TPEx sometimes pauses longer than 2 s before the first byte.
SOCKET_TIMEOUT = (4, 8)
SOCKET_TIMEOUTS = {'TWO': TPEX_BACKGROUND_TIMEOUT}  # TPEx is often slow to start answering a GitHub runner.
ATTEMPTS = 3
BACKOFF_SECONDS = (2, 5)
DB_SECONDS = 15


def get(key, default=None):
    return get_many([key], timeout_seconds=DB_SECONDS).get(key, default)


def put(key, value):
    put_many({key: value}, timeout_seconds=DB_SECONDS)


class RegistryDataError(ValueError):
    """The official answer arrived but is not a usable registry."""


class IncompleteRegistry(RegistryDataError):
    """Some records arrived but the array did not finish; reason says why."""
    def __init__(self, message, reason=''):
        super().__init__(message)
        self.reason = reason


class DownloadTimeout(TimeoutError):
    """The attempt did not finish before the market's absolute deadline."""


# Errors meaning "this download failed"; only these may fall back to the
# previous registry. Database and programming errors (including a bare
# ValueError) keep failing loudly.
DOWNLOAD_ERRORS = (requests.RequestException, ResourceLimitError,
                   RegistryDataError, TimeoutError, ConnectionError)
# fetch_json reasons that a later attempt can plausibly fix.
RETRY_REASONS = ('時間預算', '連線中斷')
_MISSING = object()


LISTING_FIELDS = ('上市日期', '上櫃日期', 'DateOfListing')


def _listing_date(row):
    """ISO date from a YYYYMMDD listing field, or None when absent or invalid."""
    from datetime import date
    for key in LISTING_FIELDS:
        raw = str(row.get(key) or '').strip()
        if re.fullmatch(r'\d{8}', raw):
            try:
                return date(int(raw[:4]), int(raw[4:6]), int(raw[6:])).isoformat()
            except ValueError:
                return None
    return None


def parse_companies(payload):
    if not isinstance(payload, list) or not payload:
        raise RegistryDataError('官方公司名錄格式異常')
    found = {}
    recognized = False
    for row in payload:
        if not isinstance(row, dict):
            raise RegistryDataError('公司名錄包含無效資料列')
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
            raise RegistryDataError('官方公司名錄代號衝突')
        found[code] = {'kind': 'STOCK', 'name': name}
        listed = _listing_date(row)
        if listed:
            # Date first listed on this exchange (TWSE 上市日期 / TPEx 上櫃日期);
            # diagnostic only, never part of the identity checks.
            found[code]['listed'] = listed
    if not recognized or not found:
        raise RegistryDataError('官方公司名錄缺少可辨識的公司代號')
    return found


def _transient(exc):
    if isinstance(exc, requests.HTTPError):
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
        return status == 429 or (isinstance(status, int) and 500 <= status < 600)
    if isinstance(exc, (NoRecordsError, IncompleteRegistry)):
        # Only the time budget or a cut stream may recover. Empty answers,
        # an unfinished first record and the fixed size cap will not.
        return exc.reason in RETRY_REASONS
    if isinstance(exc, (ResourceLimitError, RegistryDataError, DownloadTimeout)):
        return False  # redirect / non-200, bad data, or no time left
    return isinstance(exc, (requests.Timeout, requests.ConnectionError,
                            requests.exceptions.ChunkedEncodingError,
                            TimeoutError, ConnectionError))


def _bounded_call(fn, deadline, clock):
    """Run fn in a daemon thread and stop waiting at the absolute deadline.

    The thread only downloads and parses and never touches the database, so an
    abandoned attempt cannot write anything. Returns (worker, value); the
    caller must not start another attempt while an abandoned worker lives.
    """
    box = {}

    def target():
        try:
            box['value'] = fn()
        except BaseException as exc:  # re-raised in the caller
            box['error'] = exc
    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - clock()))
    if worker.is_alive():
        raise DownloadTimeout('官方公司名錄下載超過時間上限')
    if 'error' in box:
        raise box['error']
    if clock() > deadline:
        raise DownloadTimeout('官方公司名錄下載完成時已超過時間上限')
    return box['value']


def _fetch_registry(market, fetcher, seconds, socket_timeout):
    try:
        payload = fetcher(ENDPOINTS[market], max_bytes=8 * 1024 * 1024,
                          seconds=seconds, array=True, socket_timeout=socket_timeout)
    except (MalformedJSONError, UnicodeDecodeError) as exc:  # bad bytes or JSON shape
        raise RegistryDataError(str(exc)) from exc
    if not isinstance(payload, dict) or not isinstance(payload.get('records'), list):
        raise RegistryDataError('官方公司名錄回應格式異常')
    if payload.get('complete') is not True:
        raise IncompleteRegistry('官方公司名錄下載不完整，不得覆寫有效快取',
                                 payload.get('reason') or '')
    return parse_companies(payload['records'])


def _download(market, fetcher, sleep, clock=time.monotonic, budget=MARKET_BUDGET_SECONDS):
    deadline = clock() + budget
    for attempt in range(ATTEMPTS):
        remaining = deadline - clock()
        try:
            if remaining < 1:
                raise DownloadTimeout('官方公司名錄剩餘時間不足')
            seconds = min(ATTEMPT_SECONDS, remaining)
            socket_timeout = tuple(min(part, seconds) for part in SOCKET_TIMEOUTS.get(market, SOCKET_TIMEOUT))
            return _bounded_call(
                lambda: _fetch_registry(market, fetcher, seconds, socket_timeout),
                deadline, clock)
        except Exception as exc:
            wait = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
            # A timed-out worker may still be downloading: never overlap it.
            if (attempt + 1 >= ATTEMPTS or not _transient(exc)
                    or deadline - clock() - wait < 1):
                raise
            sleep(wait)


def usable_cache(market, now, old=_MISSING):
    """Age in seconds of a cached registry the universe audit would accept."""
    old = get('official:catalog:' + market, {}) if old is _MISSING else old
    if registry(old, market, now):
        return now - old['at']
    return None


def refresh(market, now=None, fetcher=fetch_json, sleep=time.sleep, clock=time.time):
    if market not in ENDPOINTS:
        raise ValueError('未知市場')
    now = clock() if now is None else now
    key = 'official:catalog:' + market
    old = get(key, {})
    if registry(old, market, now) and now - old['at'] < FRESH_SECONDS:
        return {'market': market, 'status': 'cached', 'count': len(old['data'])}
    try:
        data = _download(market, fetcher, sleep)
        finished = max(now, clock())
        record = {'at': finished, 'source': ENDPOINTS[market], 'data': data,
                  'scope': 'OFFICIAL_COMPANY_REGISTRY', 'complete': False}
        if not registry(record, market, finished):
            raise RegistryDataError('官方公司名錄未通過母體核對規則，保留舊快取')
    except DOWNLOAD_ERRORS as exc:
        failed_at = max(now, clock())
        try:
            put('v26:catalog:error:' + market, {'at': failed_at, 'error': type(exc).__name__})
        except Exception:
            pass
        # Re-check the old registry after the error write, not at start.
        age = usable_cache(market, max(failed_at, clock()), old)
        source_health.record('catalog:' + market, 'fail' if age is None else 'stale_fallback',
                             type(exc).__name__, now=failed_at)
        if age is None:
            raise
        return {'market': market, 'status': 'stale_cache', 'error': type(exc).__name__,
                'age_hours': round(age / 3600, 1), 'count': len(old['data'])}
    put(key, record)
    source_health.record('catalog:' + market, 'ok', now=finished)
    return {'market': market, 'status': 'updated', 'count': len(data)}


def run(refresher=refresh):
    """Refresh each market independently.

    A failed download only fails the step when that market has no registry the
    universe audit would still accept; otherwise the previous registry stays
    in use and the result says so (status 'stale_cache').
    """
    results = []
    for market in ('TW', 'TWO'):
        try:
            results.append(refresher(market))
        except DOWNLOAD_ERRORS as exc:
            results.append({'market': market, 'status': 'failed',
                            'error': type(exc).__name__})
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
