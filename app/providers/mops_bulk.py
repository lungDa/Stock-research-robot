"""MOPS all-market summary reports (one request covers a whole market-year).

Reports (all on mopsov.twse.com.tw, verified reachable from GitHub Actions):
- t163sb04 綜合損益表彙總 (Q4 = full-year cumulative): basic EPS, operating revenue
- t51sb02  財務分析資料彙總: return on equity (%)
- t05st09sub 股利分派情形彙總 (Big5): cash dividends per share by dividend period

Only allowlisted paths and parameters are requested; responses are size and
time bounded. Parsing is strict: an unexpected header, market caption or
column count is a contract error, never a guess. Absent values stay absent.
"""
import re
import time
import unicodedata
from datetime import date
from html.parser import HTMLParser

import requests

BASE = 'https://mopsov.twse.com.tw'
MARKETS = {'TW': 'sii', 'TWO': 'otc'}
MARKET_LABEL = {'sii': '上市', 'otc': '上櫃'}
MAX_BYTES = 8 * 1024 * 1024
MAX_SECONDS = 150
FORM = {'encodeURIComponent': '1', 'step': '1', 'firstin': '1', 'off': '1', 'isQuery': 'Y'}
PATHS = {'t163sb04': '/mops/web/ajax_t163sb04', 't51sb02': '/mops/web/ajax_t51sb02',
         't05st09sub': '/server-java/t05st09sub'}
CODE = re.compile(r'\d{4}')
EMPTY = {'', '-', '--', '---', 'NA', 'N/A', 'NULL'}


class ContractError(ValueError):
    """The official page no longer matches the parsed contract."""


class SourceBlocked(RuntimeError):
    """The source answered with its security/WAF page or a throttling notice."""


def clean(value):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value)))


def roc_year(year):
    if type(year) is not int or not 2010 <= year <= 2100:
        raise ValueError('Invalid year')
    return str(year - 1911)


def form_for(report, market, year, season='04'):
    """Return the exact POST form for one market-year (and, for t163sb04, season) of a report."""
    if market not in MARKET_LABEL:
        raise ValueError('Invalid market')
    if report == 't163sb04':
        if season not in ('01', '02', '03', '04'):
            raise ValueError('Invalid season')
        return {**FORM, 'TYPEK': market, 'year': roc_year(year), 'season': season}
    if report == 't51sb02':
        return {**FORM, 'TYPEK': market, 'year': roc_year(year)}
    if report == 't05st09sub':
        # qryType=2: by fiscal year the dividend belongs to (1 = by board-decision year).
        return {'step': '1', 'TYPEK': market, 'YEAR': roc_year(year), 'first': '', 'qryType': '2'}
    raise ValueError('Unknown report')


def decode(report, raw):
    if not isinstance(raw, (bytes, bytearray)):
        raise TypeError('raw bytes required')
    if report == 't05st09sub':
        return bytes(raw).decode('cp950', errors='replace')
    return bytes(raw).decode('utf-8')


def check_blocked(text):
    if 'FOR SECURITY REASONS' in text or '因為安全性考量' in text:
        raise SourceBlocked('MOPS security page')
    if '查詢過於頻繁' in text or '查詢過量' in text:
        raise SourceBlocked('MOPS throttling notice')


def download(report, market, year, *, session=None, season='04'):
    """One bounded POST. Returns decoded text."""
    if report not in PATHS:
        raise ValueError('Unknown report')
    form = form_for(report, market, year, season) if report == 't163sb04' else form_for(report, market, year)
    http = session or requests
    started = time.monotonic()
    chunks = []
    size = 0
    headers = {'User-Agent': 'Stock-Lighthouse/2.0', 'Accept': 'text/html',
               'Referer': BASE + '/mops/web/' + report.replace('sub', '_new' if report == 't05st09sub' else '')}
    with http.post(BASE + PATHS[report], data=form, headers=headers, timeout=(15, 60),
                   stream=True, allow_redirects=False) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ContractError('No direct successful response')
        for chunk in response.iter_content(65536):
            size += len(chunk)
            if size > MAX_BYTES:
                raise ContractError('Response exceeds size budget')
            if time.monotonic() - started > MAX_SECONDS:
                raise requests.ReadTimeout('Response time budget exceeded')
            chunks.append(chunk)
    text = decode(report, b''.join(chunks))
    check_blocked(text)
    return text


class _Tables(HTMLParser):
    """Collect every <table> as rows of (tag, text, colspan, rowspan)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self.stack = []
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == 'table':
            self.stack.append([])
        elif tag == 'tr' and self.stack:
            self.row = []
        elif tag in ('td', 'th') and self.row is not None:
            attrs = dict(attrs)

            def span(name):
                try:
                    return max(1, min(int(attrs.get(name) or 1), 64))
                except ValueError:
                    return 1
            self.cell = [tag, '', span('colspan'), span('rowspan')]
        elif tag == 'br' and self.cell is not None:
            self.cell[1] += ' '

    def handle_data(self, data):
        if self.cell is not None:
            self.cell[1] += data

    def handle_endtag(self, tag):
        if tag in ('td', 'th') and self.cell is not None and self.row is not None:
            self.row.append(tuple(self.cell))
            self.cell = None
        elif tag == 'tr' and self.row is not None and self.stack:
            if self.cell is not None:
                self.row.append(tuple(self.cell))
                self.cell = None
            if self.row:
                self.stack[-1].append(self.row)
            self.row = None
        elif tag == 'table' and self.stack:
            self.tables.append(self.stack.pop())


def tables(html):
    parser = _Tables()
    parser.feed(html)
    parser.close()
    return parser.tables


def _leaf_columns(header_rows):
    """Resolve a (possibly two-level) header with colspan/rowspan to leaf names."""
    width = sum(c[2] for c in header_rows[0])
    grid = [[None] * width for _ in header_rows]
    for r, row in enumerate(header_rows):
        col = 0
        for _, text, colspan, rowspan in row:
            while col < width and grid[r][col] is not None:
                col += 1
            if col + colspan > width:
                raise ContractError('Header width mismatch')
            for rr in range(r, min(len(header_rows), r + rowspan)):
                for cc in range(col, col + colspan):
                    grid[rr][cc] = (clean(text), colspan > 1)
            col += colspan
    leaves = []
    for c in range(width):
        name = None
        for r in range(len(header_rows) - 1, -1, -1):
            cell = grid[r][c]
            if cell is not None and not cell[1]:
                name = cell[0]
                break
        if name is None:
            raise ContractError('Header leaf missing')
        leaves.append(name)
    return leaves


def records(html, first_column='公司代號'):
    """Yield dicts per data row for every table whose header starts with first_column.

    Header rows repeat inside long tables; each repeat must match the first.
    """
    first = clean(first_column)
    for table in tables(html):
        columns = None
        index = 0
        while index < len(table):
            row = table[index]
            if row and row[0][0] == 'th' and clean(row[0][1]).startswith(first):
                header = [row]
                span = max(c[3] for c in row)
                header += table[index + 1:index + span]
                if any(c[0] != 'th' for h in header for c in h):
                    raise ContractError('Header rows mixed with data')
                leaves = _leaf_columns(header)
                if columns is not None and leaves != columns:
                    raise ContractError('Repeated header differs')
                columns = leaves
                index += span
                continue
            index += 1
            if columns is None or not row or row[0][0] != 'td':
                continue
            if len(row) == 1:
                continue  # Note rows spanning the table, not company data.
            if len(row) != len(columns):
                raise ContractError('Data row width mismatch')
            yield dict(zip(columns, (c[1] for c in row)))


def number(text):
    value = unicodedata.normalize('NFKC', str(text)).strip().replace(' ', '')
    if value.upper() in EMPTY:
        return None
    if not re.fullmatch(r'-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?', value):
        raise ContractError('Invalid numeric value')
    return float(value.replace(',', ''))


def _caption(html):
    return clean(re.sub(r'<[^>]+>', ' ', html[:200000]))


def _code(raw):
    text = unicodedata.normalize('NFKC', str(raw)).strip()
    match = re.match(r'(\d{4}[A-Z0-9]*)', text)
    return match[1] if match else None


def parse_income(html, market, year):
    """t163sb04 Q4: {code: {'eps': float|None, 'revenue_thousand': float|None}}."""
    caption = _caption(html)
    if MARKET_LABEL[market] + '公司第四季資料' not in caption:
        raise ContractError('Income caption mismatch')
    if '單位:新台幣仟元' not in caption:
        raise ContractError('Income unit missing')
    out = {}
    eps_column = clean('基本每股盈餘（元）')
    revenue_column = clean('營業收入')
    tables_seen = 0
    for row in records(html):
        code = _code(row.get(clean('公司代號'), ''))
        if code is None or not CODE.fullmatch(code):
            continue
        if eps_column not in row:
            raise ContractError('EPS column missing')
        tables_seen += 1
        if code in out:
            raise ContractError('Duplicate company in income summary')
        out[code] = {'eps': number(row[eps_column]),
                     'revenue_thousand': number(row[revenue_column]) if revenue_column in row else None}
    if not tables_seen:
        raise ContractError('No income rows')
    return out


def parse_ratios(html, market, year):
    """t51sb02: {code: {'roe_pct': float|None, 'eps': float|None}}."""
    caption = _caption(html)
    if MARKET_LABEL[market] + '公司' + roc_year(year) + '年度' not in caption:
        raise ContractError('Ratio caption mismatch')
    roe = clean('權益報酬率(%)')
    eps = clean('每股盈餘(元)')
    out = {}
    for row in records(html):
        code = _code(row.get(clean('公司代號'), ''))
        if code is None or not CODE.fullmatch(code):
            continue
        if roe not in row or eps not in row:
            raise ContractError('Ratio columns missing')
        if code in out:
            raise ContractError('Duplicate company in ratio summary')
        out[code] = {'roe_pct': number(row[roe]), 'eps': number(row[eps])}
    if not out:
        raise ContractError('No ratio rows')
    return out


# A cash dividend is final when the shareholders' meeting approved it, or when
# the board decided it and the source states that no shareholders' meeting is
# required for it (quarterly/half-year distributions, Company Act art. 228-1,
# or board-authorised cash distributions, art. 240). Proposals never count.
AGM_FINAL = ('股東會確認', '股東會決議')
BOARD_CASH_FINAL = ('現金股利經董事會決議',)
PERIOD = re.compile(r'(\d{2,3})/(\d{2})/(\d{2})~(\d{2,3})/(\d{2})/(\d{2})')
# Accepted ways to tile a fiscal year: annual, two halves, four quarters.
TILINGS = {
    (('01-01', '12-31'),),
    (('01-01', '06-30'), ('07-01', '12-31')),
    (('01-01', '03-31'), ('04-01', '06-30'), ('07-01', '09-30'), ('10-01', '12-31')),
}


def _roc_date(y, m, d):
    return date(int(y) + 1911, int(m), int(d))


def cash_final(progress, agm_date):
    progress = clean(progress)
    if progress in AGM_FINAL:
        return True
    if progress.startswith(BOARD_CASH_FINAL):
        return True
    return progress == '董事會決議' and clean(agm_date) == '不適用'


def parse_dividends(html, market, year):
    """t05st09sub queried by fiscal year (qryType=2).

    Returns {'items': [...], 'rejected': {code: reason}}. Each item is one
    final common-share cash distribution period with its three components.
    A company whose row cannot be read is rejected as a whole (never zeroed).
    """
    caption = _caption(html)
    shown = re.search(r'股利所屬年度:(\d+)', caption)
    if '股利分派情形彙總表' not in caption or not shown or shown[1] != roc_year(year):
        raise ContractError('Dividend caption or fiscal year mismatch')
    name_col = clean('公司代號名稱')
    progress_col = clean('決議（擬議）進度')
    period_col = clean('股利所屬期間')
    agm_col = clean('股東會日期')
    # From fiscal 2020 the report splits reserve and capital-surplus cash into
    # two columns; earlier years show them combined in one. Either layout
    # carries the complete cash per share; only the sum is used downstream.
    layouts = ([clean('盈餘分配之現金股利(元/股)'), clean('法定盈餘公積發放之現金(元/股)'),
                clean('資本公積發放之現金(元/股)')],
               [clean('盈餘分配之現金股利(元/股)'), clean('法定盈餘公積、資本公積發放之現金(元/股)')])
    items = []
    rejected = {}
    codes = set()
    rows = 0
    for row in records(html, first_column='公司代號名稱'):
        rows += 1
        split = all(c in row for c in layouts[0][1:])
        combined = layouts[1][1] in row
        if combined and any(c in row for c in layouts[0][1:]):
            raise ContractError('Dividend columns ambiguous')
        parts = layouts[0] if split else layouts[1] if combined else None
        if parts is None or any(c not in row for c in (name_col, progress_col, period_col, agm_col, *parts)):
            raise ContractError('Dividend columns missing')
        raw = unicodedata.normalize('NFKC', row[name_col]).strip()
        match = re.fullmatch(r'(\d{4})\s*-\s*\S.*', raw, flags=re.S)
        if not match:
            continue  # Preferred shares (1101B), TDRs and other classes.
        code = match[1]
        codes.add(code)
        period = PERIOD.fullmatch(clean(row[period_col]))
        try:
            if not period:
                raise ValueError('period format')
            start = _roc_date(*period.groups()[:3])
            end = _roc_date(*period.groups()[3:])
            if start.year != year or end.year != year or start > end:
                raise ValueError('period outside fiscal year')
            values = [number(row[c]) for c in parts]
            if any(v is None or v < 0 for v in values):
                raise ValueError('cash component missing')
        except (ValueError, ContractError) as exc:
            rejected[code] = str(exc)[:40]
            continue
        if not cash_final(row[progress_col], row[agm_col]):
            continue
        if clean(row[progress_col]) in AGM_FINAL:
            agm = re.fullmatch(r'(\d{2,3})/(\d{2})/(\d{2})', clean(row[agm_col]))
            try:
                if not agm or _roc_date(*agm.groups()) <= end:
                    raise ValueError('AGM date')
            except ValueError:
                rejected[code] = 'AGM date invalid'
                continue
        items.append({'code': code, 'start': start.isoformat(), 'end': end.isoformat(),
                      'components': values, 'progress': clean(row[progress_col])})
    if not rows:
        raise ContractError('No dividend rows')
    return {'items': items, 'rejected': rejected, 'codes': sorted(codes)}


def fiscal_year_dividends(parsed, year):
    """One fiscal year's resolved cash dividends per share, per company.

    Accepted only when the final periods tile the year as annual, two halves
    or four quarters. Duplicate periods must be identical in every component;
    any conflict or rejected row blocks the company-year.
    Returns {code: {'cash_per_share', 'periods', 'progress'}}.
    """
    by_code = {}
    for item in parsed['items']:
        by_code.setdefault(item['code'], []).append(item)
    out = {}
    for code, items in by_code.items():
        if code in parsed.get('rejected', {}):
            continue
        periods = {}
        conflict = False
        for item in items:
            key = (item['start'], item['end'])
            old = periods.get(key)
            if old is None:
                periods[key] = item
            elif old['components'] != item['components']:
                conflict = True
        if conflict:
            continue
        shape = tuple(sorted((s[5:], e[5:]) for s, e in periods))
        if shape not in TILINGS:
            continue
        ordered = [periods[k] for k in sorted(periods)]
        out[code] = {'cash_per_share': round(sum(sum(p['components']) for p in ordered), 8),
                     'periods': [p['start'] + '~' + p['end'] for p in ordered],
                     'progress': sorted({p['progress'] for p in ordered})}
    return out


def year_verified(income, ratios, minimum=0.8):
    """The income summary page does not print its year; bind it to the year by
    agreement with the same year's ratio summary (whose caption names the year).

    Returns (verified, agreeing, compared).
    """
    compared = agreeing = 0
    for code, row in income.items():
        other = ratios.get(code, {}).get('eps')
        if row.get('eps') is None or other is None:
            continue
        compared += 1
        if abs(row['eps'] - other) <= 0.011:
            agreeing += 1
    return compared >= 50 and agreeing >= minimum * compared, agreeing, compared
