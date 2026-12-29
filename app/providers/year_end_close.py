"""Unadjusted closing prices of the last trading session of a calendar year.

TWSE MI_INDEX (listed) and TPEx dailyQuotes (OTC) each give a whole market's
closes for one date in one request. The year's last session is found by
walking back from 31 December over days the exchange reports as having no
trading; a network or format error never moves the search to an earlier day.
"""
import json
import re
import time
from datetime import date, timedelta

import requests

from app.providers.taiwan_official import numeric, parse_dated_tw_snapshot, trading_date

TWSE_URL = 'https://www.twse.com.tw/exchangeReport/MI_INDEX'
TPEX_URL = 'https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes'
SOURCE = {'sii': 'TWSE_MI_INDEX', 'otc': 'TPEx_dailyQuotes'}
MAX_BYTES = 16 * 1024 * 1024
MAX_SECONDS = 60
LOOKBACK_DAYS = 12
PAUSE_SECONDS = 3
CODE = re.compile(r'\d{4}')
TPEX_TABLES = ('上櫃股票行情', '管理股票')


class SourceBlocked(RuntimeError):
    """The exchange refused the request (HTTP 403/429 or a throttling page)."""


def _get_json(url, params, session=None):
    http = session or requests
    started = time.monotonic()
    chunks = []
    size = 0
    with http.get(url, params=params, timeout=(15, 45), stream=True, allow_redirects=False,
                  headers={'User-Agent': 'Stock-Lighthouse/2.0', 'Accept': 'application/json'}) as response:
        if response.status_code in (403, 429):
            raise SourceBlocked(f'http_{response.status_code}')
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError('No direct successful response')
        for chunk in response.iter_content(65536):
            size += len(chunk)
            if size > MAX_BYTES:
                raise ValueError('Response exceeds size budget')
            if time.monotonic() - started > MAX_SECONDS:
                raise requests.ReadTimeout('Response time budget exceeded')
            chunks.append(chunk)
    text = b''.join(chunks).decode('utf-8-sig')
    if text.lstrip().startswith('<'):
        raise SourceBlocked('html_page')
    return json.loads(text)


def parse_twse(payload, day):
    """{code: close} for ``day``, or None when TWSE reports no session that day."""
    if isinstance(payload, dict) and payload.get('stat') not in ('OK', 'ok') and '沒有符合條件' in str(payload.get('stat')):
        return None
    rows = parse_dated_tw_snapshot(payload, day)
    return {code: row['close'] for code, row in rows.items() if CODE.fullmatch(code)}


def parse_tpex(payload, day):
    """{code: close} for ``day``, or None when TPEx reports no session that day."""
    parsed = parse_tpex_rows(payload, day)
    return None if parsed is None else parsed[0]


def parse_tpex_rows(payload, day, codes=CODE, split_malformed=False):
    """({code: close}, {code: name}, [codes listed without a close]) for
    ``day``, or None when TPEx reports no session that day. Every table used
    must carry the requested date when it states one. ``codes``: which ids count
    (default: four-digit stocks, as the year-end yield needs). ``split_malformed``: return a
    fourth item, the codes whose close is neither a price nor a no-trade dash ('---'), which
    then stay out of the no-close list."""
    if not isinstance(payload, dict) or str(payload.get('stat', '')).lower() != 'ok':
        raise ValueError('Invalid TPEx closing report')
    if trading_date(payload.get('date')) != day.isoformat():
        raise ValueError('TPEx closing report date mismatch')
    tables = [t for t in payload.get('tables', []) if isinstance(t, dict)]
    main = [t for t in tables if t.get('title') == TPEX_TABLES[0]]
    if len(main) != 1:
        raise ValueError('Ambiguous TPEx closing table')
    if not main[0].get('data'):
        if main[0].get('date') and trading_date(main[0]['date']) != day.isoformat():
            raise ValueError('TPEx closing table date mismatch')
        if main[0].get('totalCount') in (0, '0'):
            return None
        raise ValueError('TPEx closing table without rows')
    out, names, no_close, malformed = {}, {}, [], []
    for table in tables:
        if table.get('title') not in TPEX_TABLES or not table.get('data'):
            continue
        if table.get('date') and trading_date(table['date']) != day.isoformat():
            raise ValueError('TPEx closing table date mismatch')
        fields = table.get('fields') or []
        if '代號' not in fields or '收盤' not in fields:
            raise ValueError('TPEx closing table fields changed')
        at, close_at = fields.index('代號'), fields.index('收盤')
        name_at = fields.index('名稱') if '名稱' in fields else None
        for raw in table['data']:
            if not isinstance(raw, list) or len(raw) != len(fields):
                raise ValueError('Invalid TPEx closing row')
            code = str(raw[at]).strip()
            if not codes.fullmatch(code):
                continue
            value = numeric(raw[close_at])
            if value is None or value <= 0:
                if split_malformed and not re.fullmatch(r'-{1,3}', str(raw[close_at]).strip()):
                    malformed.append(code)
                else:
                    no_close.append(code)
                continue
            if code in out and out[code] != value:
                raise ValueError('Conflicting TPEx closing rows')
            out[code] = value
            if name_at is not None and str(raw[name_at]).strip():
                names[code] = str(raw[name_at]).strip()
    if not out:
        raise ValueError('No usable TPEx closing prices')
    result = out, names, sorted(set(no_close) - set(out))
    return (*result, sorted(set(malformed) - set(out))) if split_malformed else result


def fetch_day(market, day, session=None):
    if market == 'sii':
        payload = _get_json(TWSE_URL, {'response': 'json', 'date': day.strftime('%Y%m%d'), 'type': 'ALLBUT0999'},
                            session)
        return parse_twse(payload, day)
    if market == 'otc':
        payload = _get_json(TPEX_URL, {'date': day.strftime('%Y/%m/%d'), 'id': '', 'response': 'json'}, session)
        return parse_tpex(payload, day)
    raise ValueError('Invalid market')


def year_end(market, year, *, session=None, sleep=time.sleep, fetch=None):
    """Return {'date': ISO day, 'closes': {code: close}} for the year's last session."""
    fetch = fetch or fetch_day
    day = date(year, 12, 31)
    for attempt in range(LOOKBACK_DAYS):
        if day.weekday() < 5:
            if attempt:
                sleep(PAUSE_SECONDS)
            closes = fetch(market, day, session=session) if fetch is fetch_day else fetch(market, day)
            if closes is not None:
                return {'date': day.isoformat(), 'closes': closes}
        day -= timedelta(days=1)
    raise ValueError('No trading session found near year end')
