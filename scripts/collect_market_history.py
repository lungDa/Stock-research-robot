"""Collect whole-market official daily quotes, including stocks delisted since. Research only.

  python -m scripts.collect_market_history DIR --start 2021-10-01 --minutes 300

One file per market and session, DIR/<sii|otc>/<year>/<date>.csv.gz, from TWSE MI_INDEX and TPEx
dailyQuotes: prices as published (unadjusted), four-digit companies only. A day the exchange
reports as closed gets an empty <date>.closed; Saturdays are asked too (make-up sessions once
existed), and a recent empty answer is not trusted, since the report may only be late. Files are never rewritten, newest days come first, so
any interrupted run leaves a usable recent stretch and the next one continues. The official
delisting lists are saved as DIR/delisted/<date>-from-<year>.json. An exchange that refuses is left alone.
"""
import argparse
import csv
import gzip
import io
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

from app.providers.taiwan_official import trading_date
from app.providers.year_end_close import (TPEX_TABLES, TPEX_URL, TWSE_URL, SourceBlocked, _get_json, parse_tpex,
                                          parse_twse)
from app.services.freshness import TAIPEI

COLUMNS = ('code', 'name', 'open', 'high', 'low', 'close', 'shares', 'value', 'sign', 'change', 'next_reference')
FIELDS = {'sii': ('證券代號', '證券名稱', '開盤價', '最高價', '最低價', '收盤價', '成交股數', '成交金額',
                  '漲跌(+/-)', '漲跌價差', None),
          'otc': ('代號', '名稱', '開盤', '最高', '最低', '收盤', '成交股數', '成交金額(元)', None, '漲跌', '次日參考價')}
PAUSE_SECONDS = {'sii': 3.5, 'otc': 4.0}
# TPEx left about a third of the requests unanswered on 2026-12-31, for minutes at a time: ask for
# the same day again after these waits, and rest before going on when several days fail in a row.
RETRY_SECONDS = (10, 60)
REST_SECONDS = 600
MAX_RESTS = 3
MIN_COMPANIES = 500
FINAL_AFTER_DAYS = 10
OLDEST = date(2010, 1, 1)
MAX_FAILURES = 5   # Days in a row, each asked three times: the exchange is not answering.
TWSE_DELISTED = 'https://openapi.twse.com.tw/v1/company/suspendListingCsvAndHtml'
TPEX_DELISTED = 'https://www.tpex.org.tw/www/zh-tw/company/deListed'


def fetch(market, day, session=None):
    if market == 'sii':
        return _get_json(TWSE_URL, {'response': 'json', 'date': day.strftime('%Y%m%d'), 'type': 'ALLBUT0999'}, session)
    return _get_json(TPEX_URL, {'date': day.strftime('%Y/%m/%d'), 'id': '', 'response': 'json'}, session)


def rows_of(market, payload, day):
    """Rows for COLUMNS, or None on a day without a session. Raises on anything unexpected."""
    closes = (parse_twse if market == 'sii' else parse_tpex)(payload, day)   # Date, table and close checks.
    if closes is None:
        return None
    if len(closes) < MIN_COMPANIES:
        raise ValueError('too few companies')
    rows = []
    for table in payload['tables']:
        fields = [re.sub(r'\s', '', str(name)) for name in table.get('fields') or []]
        if market == 'otc' and table.get('title') not in TPEX_TABLES or FIELDS[market][0] not in fields:
            continue
        if market == 'sii' and '每日收盤行情' not in str(table.get('title')):
            continue
        at = [None if name is None else fields.index(name) for name in FIELDS[market]]
        for raw in table.get('data') or []:
            if re.fullmatch(r'[1-9]\d{3}', str(raw[at[0]]).strip()):
                rows.append(['' if i is None else re.sub(r'<[^>]*>|,', '', str(raw[i])).strip() for i in at])
    if len({row[0] for row in rows}) != len(rows):
        raise ValueError('a company is listed twice')
    return sorted(rows)


def write(path, rows):
    text = io.StringIO()
    csv.writer(text, lineterminator='\n').writerows([COLUMNS, *rows])
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix('.part')
    part.write_bytes(gzip.compress(text.getvalue().encode(), mtime=0))
    part.replace(path)


def unanswered(error):
    """No answer, or a server error (5xx). Anything the exchange did answer is not worth repeating."""
    status = getattr(getattr(error, 'response', None), 'status_code', None)
    return isinstance(error, requests.RequestException) and (status is None or status >= 500)


def collect(root, market, start, end, deadline, *, today=None, get=fetch, sleep=time.sleep, clock=time.monotonic):
    today = today or datetime.now(TAIPEI).date()
    result = {'saved': 0, 'closed': 0, 'failed': [], 'stopped': None}
    in_a_row = rests = 0
    day = end + timedelta(1)
    while day > start:
        day -= timedelta(1)
        base = root / market / str(day.year) / day.isoformat()
        done, closed = base.with_suffix('.csv.gz'), base.with_suffix('.closed')
        if day.weekday() == 6 or done.exists() or closed.exists():
            continue
        if clock() > deadline:
            result['stopped'] = 'time'
            break
        try:
            for wait in (*RETRY_SECONDS, None):
                try:
                    payload = get(market, day)
                    break
                except requests.RequestException as error:
                    if wait is None or not unanswered(error) or clock() + wait > deadline:
                        raise
                    result['retries'] = result.get('retries', 0) + 1
                    sleep(wait)
            rows = rows_of(market, payload, day)
            if rows is None and (today - day).days < FINAL_AFTER_DAYS:
                result['empty_recent'] = result.get('empty_recent', 0) + 1
            elif rows is None:
                closed.parent.mkdir(parents=True, exist_ok=True)
                closed.touch()
                result['closed'] += 1
            else:
                write(done, rows)
                result['saved'] += 1
            in_a_row = rests = 0
        except SourceBlocked as error:
            result['stopped'] = str(error)
            break
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
            result['failed'].append(f'{day} {type(error).__name__}')
            in_a_row += 1
            if in_a_row == MAX_FAILURES:
                # Waiting helps an exchange that does not answer, not one that answers something else.
                if not unanswered(error) or rests == MAX_RESTS or clock() + REST_SECONDS > deadline:
                    result['stopped'] = 'failures'
                    break
                rests, in_a_row = rests + 1, 0
                sleep(REST_SECONDS)
            else:
                sleep(20)
        sleep(PAUSE_SECONDS[market])
    return result


def _patient(url, params, get=_get_json, sleep=time.sleep):
    for wait in (20, 60, None):
        try:
            return get(url, params)
        except requests.RequestException:
            if wait is None:
                raise
            sleep(wait)


def delisted(start_year, end_year, get=_patient, sleep=time.sleep):
    """{'sii': {code: [date, name, reason]}, 'otc': ...}, four-digit companies. TWSE gives no reason.
    Transfers to the other exchange are on these lists too: the reader tells them apart."""
    out = {'sii': {}, 'otc': {}}
    for row in get(TWSE_DELISTED, {}):
        out['sii'][row['Code'].strip()] = [trading_date(row['DelistingDate']), row['Company'].strip(), '']
    for year in range(start_year, end_year + 1):
        table = get(TPEX_DELISTED, {'date': str(year), 'response': 'json'})['tables'][0]
        fields = table['fields']
        code, name, day, reason = (next(i for i, field in enumerate(fields) if word in field)
                                   for word in ('代號', '名稱', '日期', '原因'))
        for row in table['data']:
            out['otc'][str(row[code]).strip()] = [trading_date(row[day]), str(row[name]).strip(),
                                                 str(row[reason]).strip()]
        sleep(PAUSE_SECONDS['otc'])
    return {market: {code: value for code, value in sorted(codes.items())
                     if re.fullmatch(r'[1-9]\d{3}', code) and int(value[0][:4]) >= start_year}
            for market, codes in out.items()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--start', type=date.fromisoformat, required=True)
    parser.add_argument('--minutes', type=float, default=300)
    args = parser.parse_args(argv)
    today = datetime.now(TAIPEI).date()
    if not OLDEST <= args.start < today:
        parser.error(f'--start must be from {OLDEST} to yesterday')
    deadline = time.monotonic() + args.minutes * 60
    lists = args.root / 'delisted' / f'{today}-from-{args.start.year}.json'
    if not lists.exists():
        try:
            found = delisted(args.start.year, today.year)
            if not all(found.values()):
                raise ValueError('empty list')
            lists.parent.mkdir(parents=True, exist_ok=True)
            lists.write_text(json.dumps(found, ensure_ascii=False, indent=0) + '\n')
        except (requests.RequestException, SourceBlocked, ValueError, KeyError, StopIteration) as error:
            print(f'delisting lists not saved, the next run tries again: {type(error).__name__}')
    # Yesterday at the latest: today's report may still be missing, which looks like a closed day.
    end = today - timedelta(1)
    with ThreadPoolExecutor(2) as pool:   # One polite request at a time per exchange.
        jobs = {market: pool.submit(collect, args.root, market, args.start, end, deadline) for market in FIELDS}
        result = {market: job.result() for market, job in jobs.items()}
    print('MARKET_HISTORY_RESULT ' + json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
