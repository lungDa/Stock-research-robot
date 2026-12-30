"""台股官方盤後資料。價格不還原，不依賴 Yahoo；缺資料不補造。"""
import json
import logging
import math
import re
import time
import unicodedata
from contextvars import ContextVar
from datetime import date
from io import StringIO
from threading import Lock
from urllib.parse import urlparse

import pandas as pd
import requests
from app.db import get, put, forget_shared
from app.services.freshness import local_now, needs_evening_refresh

log = logging.getLogger(__name__)
_lock = Lock()
_last_request = {}
# 全市場輪掃只讀既有月快取；個股與自選追蹤才允許回補。
history_months = ContextVar("taiwan_history_months", default=1)
ALLOWED_HOSTS = {'openapi.twse.com.tw', 'www.twse.com.tw', 'isin.twse.com.tw', 'www.tpex.org.tw'}


_warning_until = {}
def warn_once(key, message):
    now = time.monotonic()
    if now >= _warning_until.get(key, 0):
        log.warning('%s（同類警告5分鐘內不重複）', message)
        _warning_until[key] = now + 300


def numeric(value):
    try:
        value=unicodedata.normalize('NFKC',str(value)).replace('−','-').replace(',', '').strip()
        if re.fullmatch(r'\(\d+(?:\.\d+)?\)',value):value='-'+value[1:-1]
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def trading_date(value):
    value = str(value).strip()
    parts = re.split(r'[/\-]', value)
    if len(parts) == 3:
        y, m, d = map(int, parts)
    elif value.isdigit() and len(value) in (7, 8):
        y, m, d = int(value[:-4]), int(value[-4:-2]), int(value[-2:])
    else:
        raise ValueError('官方資料日期格式無法辨識')
    if y < 1911:
        y += 1911
    return date(y, m, d).isoformat()


from app.providers.bounded_http import TPEX_BACKGROUND_SECONDS, TPEX_BACKGROUND_TIMEOUT  # noqa: E402


def _request(url, params=None, *, seconds=6, socket_timeout=(2, 2)):
    from app.providers.bounded_http import fetch_json
    host = urlparse(url).hostname
    if host not in ALLOWED_HOSTS:
        raise ValueError('非允許的官方來源')
    with _lock:
        delay = 3 - (time.monotonic() - _last_request.get(host, -10))
        if delay > 0: time.sleep(delay)
        _last_request[host] = time.monotonic()
    is_snapshot = 'STOCK_DAY_ALL' in url or 'daily_close_quotes' in url
    # The TPEx whole-market file lists warrants too: ~5.4 MB on 2026-12-17
    # (13,771 rows). A 1 MiB cap silently dropped the codes after ~6997,
    # i.e. 164 registered OTC stocks. TWSE STOCK_DAY_ALL is ~0.3 MB.
    limit = (8 * 1048576 if 'daily_close_quotes' in url else 1048576) if is_snapshot else 131072
    return fetch_json(url, params, max_bytes=limit,
                      seconds=seconds, array=is_snapshot, socket_timeout=socket_timeout)


class SourceCooldown(RuntimeError):
    """A recent download failed; this call did not contact the source."""


def cached(key, ttl, loader, min_fetched_at=None, report=None, accept=None):
    """min_fetched_at: a copy fetched before this epoch time is too old even
    within its TTL (e.g. fetched before the session's close was published).
    accept(data): a stored copy failing it is fetched again (e.g. a cut-short
    market file for a background caller). report (dict): filled with
    'source' ('cache' or 'network') and 'previous' (the stored data seen
    before this call, or None)."""
    key = 'official:' + key
    def usable(record):
        if not record:
            return False
        if min_fetched_at is not None and record.get('at', 0) < min_fetched_at:
            return False
        if accept is not None and not accept(record.get('data')):
            return False
        if key.startswith('official:snapshot:'):
            dates = [v.get('date','') for v in record['data'].values() if isinstance(v,dict) and 'date' in v]
            if needs_evening_refresh(record['at'], max(dates,default='')):
                return False
        return time.time() - record['at'] < ttl
    record = get(key)
    if report is not None:
        report.update(source='cache', previous=(record or {}).get('data'))
    if usable(record):
        return record['data']
    # A run-wide shared copy may predate another job's fresh write: check the
    # database itself before downloading or applying the failure cooldown.
    if forget_shared([key]):
        record = get(key)
        if report is not None:
            report['previous'] = (record or {}).get('data')
        if usable(record):
            return record['data']
    failure = get(key + ':failure', {})
    if time.time() < failure.get('until', 0):
        raise SourceCooldown('官方來源冷卻中')
    try:
        data = loader()
        put(key, {'at': time.time(), 'data': data})
        if report is not None:
            report['source'] = 'network'
        return data
    except Exception:
        # 失敗也快取，避免掃描數百檔時重打整個市場端點。
        put(key + ':failure', {'until': time.time() + 300})
        raise


def _pick(row, *names):
    for name in names:
        if name in row and row[name] not in (None, ''):
            return row[name]
    return None


def snapshot(market, *, background=False, seconds=None):
    """Whole-market official daily closes (cached one hour).

    background=True is for scheduled jobs that can wait: TPEx often needs
    more than two seconds to start answering a GitHub runner (ReadTimeout on
    2026-12-17/18 left 930 OTC stocks unranked). The shared TPEx background
    budget applies unless the caller has room for more (seconds): the file
    is ~5.3 MB and the ranking job allows 45 s. Interactive callers keep
    the short default so a slow TPEx cannot hold a page or a history budget."""
    url = ('https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL' if market == 'TW'
           else 'https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes')
    def load():
        payload = (_request(url, seconds=seconds or TPEX_BACKGROUND_SECONDS, socket_timeout=TPEX_BACKGROUND_TIMEOUT)
                   if market == 'TWO' and background else _request(url))
        complete = payload.get('complete', True) if isinstance(payload, dict) else True
        rows = payload.get('records', []) if isinstance(payload, dict) else payload
        if not isinstance(rows, list) or not rows:
            raise ValueError('官方每日行情格式異常或為空')
        out = {}
        # Listed on the official report for a date but without a closing price
        # (no trade that day): recorded so a missing price can be told apart
        # from a missing row. Never used as a price.
        no_close = {}
        for row in rows:
            code = str(_pick(row, 'Code', 'SecuritiesCompanyCode', 'CompanyCode', '代號', '證券代號') or '')
            close = numeric(_pick(row, 'ClosingPrice', 'Close', '收盤', '收盤價'))
            try:
                day = trading_date(_pick(row, 'Date', '日期', '資料日期'))
            except (ValueError, TypeError):
                continue
            if not code:
                continue
            if close is None or close <= 0:
                no_close[code] = day
                continue
            out[code] = {'date': day, 'close': close,
                         'name': _pick(row, 'Name', 'CompanyName', 'SecuritiesCompanyName', '名稱', '證券名稱') or code}
        if not out:
            raise ValueError('官方每日行情沒有可解析的日期與收盤價')
        out['_meta'] = {'complete': complete, 'no_close': no_close}
        return out
    # A background caller has time for the whole file: a cut-short copy
    # saved by a short interactive call is fetched again.
    accept = (lambda data: (data or {}).get('_meta', {}).get('complete') is not False) if background else None
    return cached('snapshot:' + market, 3600, load, accept=accept)



def parse_dated_tw_snapshot(payload, day):
    """Strict date-bound TWSE MI_INDEX table; no use of adjacent index tables."""
    if not isinstance(payload, dict) or payload.get('stat') not in ('OK','ok'):
        raise ValueError('Invalid TWSE closing report')
    if trading_date(payload.get('date')) != day.isoformat():
        raise ValueError('TWSE closing report date mismatch')
    tables = [t for t in payload.get('tables', []) if isinstance(t, dict)
              and '每日收盤行情' in str(t.get('title',''))
              and all(k in t.get('fields', []) for k in ('證券代號','證券名稱','收盤價'))]
    if len(tables) != 1:
        raise ValueError('Ambiguous closing-price table')
    table=tables[0]
    title=f'{day.year-1911}年{day.month:02d}月{day.day:02d}日'
    if not str(table['title']).startswith(title):
        raise ValueError('Closing-price table title date mismatch')
    fields=table['fields']; out={}
    for raw in table.get('data', []):
        if not isinstance(raw,list) or len(raw)!=len(fields):
            raise ValueError('Invalid closing-price row')
        row=dict(zip(fields,raw));code=str(row['證券代號']).strip()
        value=numeric(row['收盤價'])
        if not re.fullmatch(r'\d{4}|00\d{3,4}[A-Z]?',code) or value is None or value<=0:
            continue
        item={'date':day.isoformat(),'close':value,'name':str(row['證券名稱']).strip()}
        if code in out and out[code]!=item:
            raise ValueError('Conflicting closing-price rows')
        out[code]=item
    if not out:
        raise ValueError('No usable closing prices')
    # The report excludes some instrument classes; individual coverage is measured separately.
    out['_meta']={'complete':False,'source':'TWSE_MI_INDEX'}
    return out


def dated_tw_snapshot(day):
    from app.providers.bounded_http import fetch_json
    url='https://www.twse.com.tw/exchangeReport/MI_INDEX'
    def load():
        payload=fetch_json(url,{'response':'json','date':day.strftime('%Y%m%d'),'type':'ALLBUT0999'},
                           max_bytes=1048576,seconds=10)
        return parse_dated_tw_snapshot(payload,day)
    return cached('dated_tw_snapshot:'+day.isoformat(),86400,load)


def dated_tpex_snapshot(day):
    """Date-bound TPEx daily quotes (stocks and managed stocks only, ~5 s).

    The whole-market openapi file also lists ~12,000 warrants (~5.3 MB) and
    TPEx often stalls mid-stream, so it can arrive cut short; this report is
    the supplement, never an override. A report with no session yet (not
    published, or a closed day) raises instead of caching an empty day, so a
    later run can still fill it (the failure cooldown is 5 minutes)."""
    from app.providers.year_end_close import TPEX_URL, _get_json, parse_tpex_rows
    def load():
        # Same ids as the ranking universe (jobs/refresh_universe: stocks and 00-funds) and the
        # TWSE dated report: with four-digit stocks only, TPEx ETFs were never covered, so the
        # dated share stayed ~86% and the early build could not start (2026-12-29 19:30).
        parsed=parse_tpex_rows(_get_json(TPEX_URL,{'date':day.strftime('%Y/%m/%d'),'id':'','response':'json'}),day,
                               codes=re.compile(r'\d{4}|00\d{3,4}[A-Z]?'),split_malformed=True)
        if parsed is None:
            raise ValueError('TPEx dated report has no session rows yet')
        # Only a no-trade dash is a no-close answer; any other unusable close is neither a price
        # nor an answer, so it never counts toward early readiness.
        closes,names,no_close,malformed=parsed
        out={code:{'date':day.isoformat(),'close':close,'name':names.get(code,code)} for code,close in closes.items()}
        out['_meta']={'complete':False,'source':'TPEX_DAILY_QUOTES','no_close':{code:day.isoformat() for code in no_close},
                      **({'malformed_close':len(malformed)} if malformed else {})}
        return out
    return cached('dated_tpex_snapshot:'+day.isoformat(),86400,load)


def catalog(market):
    # 商品分類屬後續完善項目；掃描不再下載龐大的ISIN HTML。
    record = get('official:catalog:' + market)
    if record:
        return record['data']
    return {}


def parse_month(payload, market):
    """用欄名比對；櫃買的成交仟股／成交張數明確換算成股數，不靠固定位置猜欄位。"""
    return parse_month_detail(payload, market)[0]


# Why an official month came back with no usable row (stored beside the month cache):
# source_no_data = the exchange says it has nothing (e.g. suspended, delisted, not yet listed);
# no_trade = the month's sessions are listed but none traded (close '--', volume 0);
# empty_table = the table is there with no rows at all.
EMPTY_MONTH_REASONS = ('source_no_data', 'no_trade', 'empty_table')


def _no_trade(close_text, volume):
    text = re.sub(r'\s+', '', str(close_text if close_text is not None else ''))
    return text in ('', '--', '---', '0', '0.00') and (volume is None or volume == 0)


def parse_month_detail(payload, market):
    """(rows, reason): reason is one of EMPTY_MONTH_REASONS when rows is empty, else None.
    A month whose rows all fail to read although they traded raises, never 'empty'."""
    tables = payload.get('tables', [payload]) if isinstance(payload, dict) else []
    out = []
    listed = no_trade = broken = recognised = unknown_schema = 0
    for table in tables:
        fields = [re.sub(r'\s+', '', str(x)) for x in table.get('fields', [])]
        close_col = next((x for x in ('收盤價', '收盤') if x in fields), None)
        volume_col = next((x for x in ('成交股數', '成交仟股', '成交千股', '成交張數') if x in fields), None)
        if '日期' not in fields or close_col is None or volume_col is None:
            if '日期' in fields and close_col is not None and table.get('data'):
                unknown_schema += 1   # Rows we cannot read: never "no trade".
            continue
        recognised += 1
        scale = 1000 if volume_col in ('成交仟股', '成交千股') else 1
        if volume_col == '成交張數':
            # TPEx switched its month page to lots (seen 2026-12-29). Per its own note a lot is
            # 1,000 shares, but 100 units for ETFs traded in a foreign currency (6th char K or C).
            code = str(payload.get('code', '')) if isinstance(payload, dict) else ''
            scale = 100 if re.fullmatch(r'\d{5}[KC]', code) else 1000
        for raw in table.get('data', []):
            listed += 1
            row = dict(zip(fields, raw))
            close = numeric(row.get(close_col))
            volume = numeric(row.get(volume_col))
            if close is None or close <= 0:
                if _no_trade(row.get(close_col), volume):
                    no_trade += 1
                else:
                    broken += 1
                continue
            try:
                day = trading_date(row['日期'])
            except (ValueError, TypeError):
                broken += 1
                continue
            out.append({'date': day, 'close': close,
                        'volume': volume * scale if volume is not None and volume >= 0 else None})
    if out:
        return out, None
    stat = str(payload.get('stat', '')) if isinstance(payload, dict) else ''
    if any(term in stat for term in ('沒有', '無資料', '很抱歉')):
        return [], 'source_no_data'
    if broken:
        raise ValueError('官方歷史資料數值無法辨識')
    if unknown_schema:
        raise ValueError('官方歷史資料欄位無法辨識')
    if recognised:
        # 欄名完整可辨識的空表：休市/停牌期間或新掛牌無交易。
        return [], ('no_trade' if no_trade and no_trade == listed else 'empty_table')
    if isinstance(payload, dict) and any(t.get('fields') for t in tables):
        # 舊行為：有日期與收盤欄但沒有資料列（無成交量欄）的空表仍視為空月。
        known = any('日期' in [re.sub(r'\s+', '', str(x)) for x in t.get('fields', [])] and
                    any('收盤' in str(x) for x in t.get('fields', [])) for t in tables)
        if known:
            return [], 'empty_table'
    raise ValueError('官方歷史資料欄位無法辨識')


def empty_month_key(market, code, first):
    return f'official:month_empty:{market}:{code}:{first:%Y%m}'


def month(code, market, first, today, min_fetched_at=None, report=None):
    def load():
        if market == 'TW':
            payload = _request('https://www.twse.com.tw/exchangeReport/STOCK_DAY',
                               {'response': 'json', 'date': first.strftime('%Y%m%d'), 'stockNo': code})
        else:
            payload = _request('https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock',
                               {'response': 'json', 'date': first.strftime('%Y/%m/%d'), 'code': code})
        rows, reason = parse_month_detail(payload, market)
        if any(not r['date'].startswith(first.strftime('%Y-%m')) for r in rows):
            raise ValueError('官方回傳月份不符')
        if reason:
            # Only empty months get this small record: it tells a suspended stock apart
            # from one that did not trade and from a broken cache (no record = unknown).
            try:
                from app.db import put
                put(empty_month_key(market, code, first), {'reason': reason, 'at': time.time()})
            except Exception:
                logging.getLogger(__name__).warning('empty month reason not stored')
        return rows
    ttl = 3600 if first.year == today.year and first.month == today.month else 7 * 86400
    return cached(f'month:{market}:{code}:{first:%Y%m}', ttl, load, min_fetched_at, report)


def build_result(symbol, rows, meta, warnings):
    frame = pd.DataFrame(rows).sort_values('date').drop_duplicates('date', keep='last')
    close = frame['close']
    count = len(close)
    # 未還原價格若出現巨大跳空，禁止自動判定波段符合，避免拆併股假訊號。
    jump = bool((close.pct_change().abs() > .30).any())
    if jump:
        warnings.append('歷史價格出現超過30%跳動，可能涉及拆併股或其他事件；波段條件暫不判定。')
    if count < 60:
        warnings.append(f'目前僅取得{count}筆日線，未滿60筆的均線條件顯示缺資料。')
    volumes = frame['volume']
    volume_ok = count >= 20 and volumes.tail(20).notna().all() and volumes.tail(20).mean() > 0
    raw_volatility = float(close.pct_change().std() * 252 ** .5 * 100) if count >= 60 and not jump else None
    code, market = symbol.rsplit('.', 1)
    return {'symbol': symbol, 'name': meta.get('name') or code, 'kind': meta.get('kind', 'UNKNOWN'),
            'currency': '未確認（可能為外幣級別）' if code[-1:] in ('K', 'M', 'S', 'C') else 'TWD',
            'price': float(close.iloc[-1]), 'date': str(frame.iloc[-1]['date']),
            'ma20': float(close.tail(20).mean()) if count >= 20 and not jump else None,
            'ma60': float(close.tail(60).mean()) if count >= 60 and not jump else None,
            # 保留舊API欄名相容性，但price_basis明確揭露此處未還原。
            'adjusted_close': float(close.iloc[-1]),
            'volume_ratio': float(volumes.iloc[-1] / volumes.tail(20).mean()) if volume_ok else None,
            'volatility': raw_volatility, 'eps': None, 'roe': None, 'pe': None,
            'debt_to_equity': None, 'expense_ratio': None, 'yield': None,
            'history': [{'date': r['date'], 'close': float(r['close']), 'volume': float(r['volume']) if pd.notna(r['volume']) else None} for r in frame.to_dict('records')],
            'source': '臺灣證券交易所 TWSE' if market == 'TW' else '證券櫃檯買賣中心 TPEx',
            'price_basis': '未還原收盤價', 'history_count': count,'corporate_action_risk':jump,
            'data_status': 'partial', 'warnings': list(dict.fromkeys(warnings))}


def refresh_cached_history(data):
    """Rebuild technicals from new month caches; never refresh quote timestamps."""
    symbol=data.get('symbol','')
    if not re.fullmatch(r'\d{4,6}[A-Z]?\.(TW|TWO)',symbol):return data
    from jobs.refresh_history import months
    from app.db import get_many
    code,market=symbol.rsplit('.',1)
    today=local_now().date()
    keys=[f'official:month:{market}:{code}:{first:%Y%m}' for first in months(today)]
    records=get_many(keys)
    if any(not records.get(k) for k in keys):return data
    stamp=max(records[k]['at'] for k in keys)
    if stamp<=data.get('history_cache_stamp',0):return data
    rows=[r for k in keys for r in records[k]['data'] if r['date']<=data.get('date','')]
    if not rows:return data
    latest=max(rows,key=lambda r:r['date'])
    if latest['date']!=data.get('date') or latest['close']!=data.get('price'):return data
    warnings=[w for w in data.get('warnings',[]) if not (w.startswith('目前僅取得') or w.startswith('最新收盤價尚未') or w.startswith('歷史價格出現'))]
    rebuilt=build_result(symbol,rows,data,warnings)
    fields=('ma20','ma60','volume_ratio','volatility','history','history_count','corporate_action_risk','warnings')
    return {**data,**{k:rebuilt[k] for k in fields},'history_cache_stamp':stamp,'technical_history_incomplete':False}


def fetch(symbol):
    """先取官方快照，最多新補1個月、讀取最近4個月快取；歷史失敗仍可顯示快照。"""
    if not re.fullmatch(r'\d{4,6}[A-Z]?\.(TW|TWO)', symbol):
        raise ValueError('台股代號格式錯誤；上櫃請加.TWO')
    code, market = symbol.rsplit('.', 1)
    today = local_now().date()
    started = time.monotonic()
    warnings = ['官方盤後日線非即時報價；價格未還原除權息，均線與波動僅供參考。',
                '此來源尚未整合EPS、ROE、ETF費用及近一年實際配息；存股缺項不會判定符合。']
    current = None
    try:
        quotes = snapshot(market)
        current = quotes.get(code)
        if not quotes.get('_meta', {}).get('complete', True):
            warnings.append('官方市場快照僅取得預算內的部分紀錄，不代表完整市場；仍以各筆實際日期為準。')
    except Exception:
        warn_once('snapshot:'+market, '官方快照暫不可用，使用可用快取或歷史資料')
        warnings.append('最新官方快照暫不可用；若歷史資料成功，將顯示其實際日期。')
    meta = {'name': current['name'] if current else code, 'kind': 'UNKNOWN'}
    try:
        meta.update(catalog(market).get(code, {}))
        if meta.get('kind') == 'UNKNOWN':
            warnings.append('商品分類尚未載入，目前顯示UNKNOWN。')
    except Exception:
        warn_once('catalog:'+market, '商品分類暫不可用，使用UNKNOWN')
        warnings.append('官方商品分類暫不可用，種類顯示UNKNOWN；不以代號猜測ETF。')
    rows = []
    first = today.replace(day=1)
    downloads_left = min(1, max(0, history_months.get()))
    for _ in range(4):
        if time.monotonic() - started > 12:
            warnings.append('歷史回補已達本次時間預算，先顯示已取得資料。')
            break
        try:
            record = get(f'official:month:{market}:{code}:{first:%Y%m}')
            ttl = 3600 if first.year == today.year and first.month == today.month else 7*86400
            if record and (time.time()-record['at'] < ttl or downloads_left == 0):
                rows.extend(record['data'])
            elif downloads_left > 0:
                downloads_left -= 1
                rows.extend(month(code, market, first, today))

        except Exception:
            warn_once('month:'+market, '官方月份暫不可用，停止本次回補')
            warnings.append('部分歷史月份暫不可用，已停止回補；不足的條件顯示缺資料。')
            break
        first = (pd.Timestamp(first) - pd.offsets.MonthBegin(1)).date()
    rows = [r for r in rows if r['date'] <= today.isoformat()]
    # 快照日期較新才附加；櫃買快照與月表成交量統計範圍不同，該點不混用量。
    missing_latest_history = bool(current and (not rows or current['date'] > max(r['date'] for r in rows)))
    if missing_latest_history and current['date'] <= today.isoformat():
        warnings.append('最新收盤價尚未併入完整月日線，波段條件暫不判定，避免跳過缺漏交易日。')
        rows.append({'date': current['date'], 'close': current['close'], 'volume': None})
    if not rows:
        raise RuntimeError(f'{symbol} 官方來源目前沒有可用日線，請確認代號/市場或稍後再試')
    result = build_result(symbol, rows, meta, warnings)
    if missing_latest_history:
        result['ma20'] = result['ma60'] = result['volume_ratio'] = None
        result['technical_history_incomplete']=True
    return result

