"""Keep the monthly revenue figures as they were published. Research only.

  python -m scripts.collect_monthly_revenue DIR

The exchanges publish only the current state: later corrections replace the first figure and
delisted companies disappear. Each run saves both official files (TWSE and TPEx open data) as
DIR/<sii|otc>/<revenue month>/<UTC time>-<hash>.json.gz, unless nothing changed since the last one. The
first file with a company tells what was known at that time. Every successful download also leaves
DIR/fetches/<UTC time>.json, so "nothing changed" can be told from "not collected".
"""
import gzip
import hashlib
import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import requests

from app.providers.year_end_close import SourceBlocked, _get_json

URLS = {'sii': 'https://openapi.twse.com.tw/v1/opendata/t187ap05_L',
        'otc': 'https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O'}
FIELDS = ('公司代號', '公司名稱', '產業別', '營業收入-當月營收', '營業收入-上月營收', '營業收入-去年當月營收',
          '累計營業收入-當月累計營收', '累計營業收入-去年累計營收', '備註')


def by_month(payload):
    """{revenue month: sorted rows of FIELDS}. Raises when a field or a code is not as documented."""
    if not isinstance(payload, list) or not payload:
        raise ValueError('empty revenue file')
    out = defaultdict(dict)
    for row in payload:
        month, code = str(row['資料年月']).strip(), str(row['公司代號']).strip()
        if not re.fullmatch(r'\d{5}', month) or not 1 <= int(month[3:]) <= 12 or not re.fullmatch(r'\w{4,6}', code):
            raise ValueError('unexpected month or code')
        values = [str(row[name]).strip() for name in FIELDS]
        if out[month].setdefault(code, values) != values:
            raise ValueError('a company is listed twice')
    return {f'{int(month[:3]) + 1911}-{month[3:]}': [rows[code] for code in sorted(rows)]
            for month, rows in out.items()}


def save(root, market, payload, now):
    """Number of new files."""
    saved = 0
    for month, rows in by_month(payload).items():
        text = json.dumps({'fields': FIELDS, 'rows': rows}, ensure_ascii=False).encode()
        digest = hashlib.sha256(text).hexdigest()[:12]
        folder = root / market / month
        if [path.name[-20:-8] for path in sorted(folder.glob('*.json.gz'))[-1:]] == [digest]:
            continue
        folder.mkdir(parents=True, exist_ok=True)
        part = folder / 'new.part'
        part.write_bytes(gzip.compress(text, mtime=0))
        part.replace(folder / f'{now:%Y%m%dT%H%M%SZ}-{digest}.json.gz')
        saved += 1
    return saved


def main(argv=None, get=_get_json):
    root = Path((argv or sys.argv[1:])[0])
    result, failed = {}, False
    for market, url in URLS.items():
        try:
            payload = get(url, {})
            now = datetime.now(timezone.utc)   # After the whole answer: never earlier than it was known.
            saved = save(root, market, payload, now)
            result[market] = {'received': f'{now:%Y-%m-%dT%H:%M:%SZ}', 'new_files': saved, 'companies': len(payload),
                              'printed': sorted({str(row['出表日期']) for row in payload}),
                              'sha256': hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()}
        except (requests.RequestException, SourceBlocked, ValueError, KeyError, TypeError) as error:
            result[market], failed = type(error).__name__, True
    good = {market: value for market, value in result.items() if type(value) is dict}
    if good:
        (root / 'fetches').mkdir(parents=True, exist_ok=True)
        (root / 'fetches' / f'{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}.json').write_text(json.dumps(good, ensure_ascii=False) + '\n')
    print('MONTHLY_REVENUE_RESULT ' + json.dumps(result))
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())
