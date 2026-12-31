"""Which sources still answer for delisted companies? Counts only, for docs/MONTHLY_REVENUE_RESEARCH.md.

  FINMIND_TOKEN=... python -m scripts.probe_delisted_sources

About 20 requests, once, by hand. Prints counts and dates, never prices, revenue or the token.
"""
import json
import os
import time
from datetime import date

import requests

from app.providers.year_end_close import SourceBlocked, _get_json

FINMIND = 'https://api.finmindtrade.com/api/v4/data'
# Listed and OTC, merger and financial distress, early and late in the study period.
CODES = ('2358', '2443', '2888', '5820', '8420', '4712')
FEEDS = ('TaiwanStockMonthRevenue', 'TaiwanStockDividendResult', 'TaiwanStockCapitalReductionReferencePrice')
EX_RIGHTS = 'https://www.twse.com.tw/exchangeReport/TWT49U'


def finmind(feed, code, token):
    reply = requests.get(FINMIND, params={'dataset': feed, 'data_id': code, 'start_date': '2015-01-01',
                                          'end_date': str(date.today())},
                         headers={'Authorization': 'Bearer ' + token}, timeout=(5, 15), allow_redirects=False)
    if reply.status_code in (402, 403, 429):
        raise SourceBlocked(f'http_{reply.status_code}')
    if reply.status_code != 200:
        return {'error': f'http_{reply.status_code}'}
    rows = reply.json().get('data')
    if not isinstance(rows, list):
        return {'error': 'no_data_field'}
    days = sorted(str(row.get('date')) for row in rows)
    return {'rows': len(rows), 'first': days[0] if days else None, 'last': days[-1] if days else None,
            'with_create_time': sum(bool(row.get('create_time')) for row in rows)}


def attempt(call, *args):
    try:
        return call(*args)
    except (requests.RequestException, ValueError, KeyError, AttributeError) as error:
        return {'error': type(error).__name__}   # The message may carry the address: not printed.


def ex_rights(year):
    payload = _get_json(EX_RIGHTS, {'response': 'json', 'strDate': f'{year}0101', 'endDate': f'{year}1231'})
    fields, rows = payload['fields'], payload['data']
    at = fields.index('股票代號')
    codes = {str(row[at]).strip() for row in rows}
    return {'rows': len(rows), 'fields': fields, 'probe_codes': sorted(codes & set(CODES))}


def main():
    token = os.environ.get('FINMIND_TOKEN', '').strip()
    if not token:
        raise SystemExit('no token')
    out = {'finmind': {}, 'twse_ex_rights': {}}
    try:
        for feed in FEEDS:
            out['finmind'][feed] = {}
            for code in CODES:
                out['finmind'][feed][code] = attempt(finmind, feed, code, token)
                time.sleep(2)
    except SourceBlocked as error:   # Refused: no further request there.
        out['finmind_blocked'] = str(error)
    try:
        for year in (2022, 2024):
            out['twse_ex_rights'][year] = attempt(ex_rights, year)
            time.sleep(4)
    except SourceBlocked as error:
        out['twse_blocked'] = str(error)
    print('DELISTED_SOURCES ' + json.dumps(out, ensure_ascii=False))
    answers = [answer for feed in out['finmind'].values() for answer in feed.values()]
    answers += out['twse_ex_rights'].values()
    return int('finmind_blocked' in out or 'twse_blocked' in out or any('error' in answer for answer in answers))


if __name__ == '__main__':
    raise SystemExit(main())
