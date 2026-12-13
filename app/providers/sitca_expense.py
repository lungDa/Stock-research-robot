"""投信投顧公會（SITCA）境內基金全年各項費用比率。

頁面是 ASP.NET WebForms。改年份後伺服器會重建「月/季/年」選單，若同一次
送出年份與「全年」，伺服器會把期間重設為12月，回傳月資料。因此先送出一次
年份，再用新的表單狀態查詢「全年」，並核對回傳頁面的選取值，避免把單月
比率當成全年。
"""
import html
import math
import re
from html.parser import HTMLParser

import requests

URL = 'https://www.sitca.org.tw/ROC/Industry/IN2211.aspx?pid=IN2222_01'
PREFIX = 'ctl00$ContentPlaceHolder1$'
MAX_BYTES = 4 * 1048576   # 2025 全年約 2.3 MB
MIN_ROWS = 300            # 2025 全年 1065 筆；過少視為格式異常
BASIS = ('投信投顧公會「各項費用比率」全年合計＝交易直接成本（手續費＋交易稅－申購買回交易費）'
         '＋會計帳列費用（經理費、保管費、保證費、其他）；占全年平均淨資產百分比，來源取兩位小數')


class ContractError(ValueError):
    """回應不是預期的全年費用比率表。"""


class NotPublished(ContractError):
    """公會尚未提供此年度或此年度尚未完整（12月未公布）。"""


def _read(response, started, seconds):
    import time
    response.raise_for_status()
    if response.status_code != 200:
        raise ContractError('公會頁面未直接回傳資料')
    body = b''
    for chunk in response.iter_content(65536):
        body += chunk
        if len(body) > MAX_BYTES:
            raise ContractError('公會頁面超過大小預算')
        if time.monotonic() - started > seconds:
            raise requests.Timeout('公會頁面超過時間預算')
    return body.decode(response.encoding or 'utf-8', errors='replace')


def _hidden(page):
    return {m.group(1): html.unescape(m.group(2)) for m in re.finditer(
        r'<input type="hidden" name="([^"]+)" id="[^"]*" value="([^"]*)"', page)}


class _Selects(HTMLParser):
    """以 HTML 屬性解析器讀取下拉選單，避免 data-value 等相似屬性被誤認。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.selects, self.current = {}, None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'select':
            self.current = []
            self.selects.setdefault(attrs.get('name'), []).append(self.current)
        elif tag == 'option' and self.current is not None:
            self.current.append(attrs)

    def handle_endtag(self, tag):
        if tag == 'select':
            self.current = None


def _menu(page, name):
    parser = _Selects()
    parser.feed(page)
    menus = parser.selects.get(PREFIX + name)
    if menus is None:
        return None
    if len(menus) != 1:
        raise ContractError('公會頁面出現重複的同名選單')
    options = menus[0]
    # 任何選項缺 value 都是格式異常，不能當成「沒有這個年度／月份」。
    if any(o.get('value') is None for o in options):
        raise ContractError('公會頁面選單格式已變更')
    return options


def _selected(page, name):
    values = [o['value'] for o in _menu(page, name) or [] if 'selected' in o]
    return values[0] if len(values) == 1 else None


def _options(page, name):
    return [o['value'] for o in _menu(page, name) or []]


def _form(page, year, period):
    data = _hidden(page)
    if '__VIEWSTATE' not in data:
        raise ContractError('公會頁面缺少表單狀態')
    data.update({PREFIX + 'ddlQ_Y': str(year), PREFIX + 'ddlQ_M': period,
                 PREFIX + 'ddlQ_Comid': '', PREFIX + 'ddlQ_Fund': '', PREFIX + 'BtnQuery': '查詢'})
    return data


def _require_full_year(page):
    periods = _options(page, 'ddlQ_M')
    if not periods or not set(periods) & {str(m) for m in range(1, 13)}:
        raise ContractError('公會頁面期間選單缺失或格式已變更')
    if 'Year' not in periods:
        raise NotPublished('公會此年度沒有全年選項')
    # 年度進行中時「全年」只是年初至今；12月出現才代表全年資料齊全。
    if '12' not in periods:
        raise NotPublished('公會此年度尚未公布12月，全年資料未齊')


def fetch_page(year, *, seconds=90, session=None):
    """回傳已核對為「指定年度、全年」的查詢結果HTML；seconds 為三次請求共用的時間上限。"""
    import time
    started = time.monotonic()
    s = session or requests.Session()
    s.headers.setdefault('User-Agent', 'Mozilla/5.0 (compatible; stock-research-robot)')

    def call(method, data=None):
        left = seconds - (time.monotonic() - started)
        if left <= 1:
            raise requests.Timeout('公會頁面超過時間預算')
        timeout = (min(10, left), min(30, left))
        with s.request(method, URL, data=data, timeout=timeout, stream=True, allow_redirects=False) as r:
            return _read(r, started, seconds)

    page = call('GET')
    years = _options(page, 'ddlQ_Y')
    if not years or not all(re.fullmatch(r'\d{4}', y) for y in years):
        raise ContractError('公會頁面年度選單缺失或格式已變更')
    if str(year) not in years:
        raise NotPublished('公會尚未提供此年度')
    # 第一次送出只為讓伺服器依年份重建期間選單。
    page = call('POST', _form(page, year, '1'))
    if _selected(page, 'ddlQ_Y') != str(year):
        raise ContractError('公會未切換至指定年度')
    _require_full_year(page)
    page = call('POST', _form(page, year, 'Year'))
    if _selected(page, 'ddlQ_Y') != str(year) or _selected(page, 'ddlQ_M') != 'Year':
        raise ContractError('公會回傳的年度或期間與查詢不符')
    _require_full_year(page)
    return page


def _cell(raw):
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', '', raw))).strip()


def _pct(text):
    m = re.fullmatch(r'(-?\d+(?:\.\d+)?)%', text)
    if not m:
        return None
    value = float(m.group(1))
    return value if math.isfinite(value) else None


HEADER = ('類型代號', '基金統編', '基金名稱')


def parse(page):
    """回傳 {基金統編: {...}}；格式不符時丟 ContractError。"""
    tables = re.findall(r'<table.*?</table>', page, re.S)
    if not tables:
        raise ContractError('公會頁面沒有表格')
    table = max(tables, key=len)
    rows = {}
    header_ok = False
    duplicates, seen = set(), set()
    for tr in re.findall(r'<tr.*?</tr>', table, re.S):
        cells = [_cell(c) for c in re.findall(r'<t[dh][^>]*>(.*?)</t[dh]>', tr, re.S)]
        if tuple(cells[:3]) == HEADER and len(cells) == 6 and cells[5].startswith('合計'):
            header_ok = True
            continue
        if len(cells) != 19 or not re.fullmatch(r'\d{8}', cells[1]):
            continue
        if cells[1] in seen:
            duplicates.add(cells[1])
        seen.add(cells[1])
        total, direct, accounting = _pct(cells[18]), None, None
        if total is None or total < 0:
            continue
        parts = [_pct(cells[i]) for i in (4, 6, 8, 10, 12, 14, 16)]
        if None not in parts:
            direct = round(parts[0] + parts[1] - parts[2], 2)
            accounting = round(sum(parts[3:]), 2)
        tax_id = cells[1]
        # 分項為來源兩位小數欄位再相加，僅供顯示；評等只用官方合計欄。
        rows[tax_id] = {'name': cells[2], 'type': cells[0], 'pct': total,
                        'direct_pct': direct, 'accounting_pct': accounting}
    for tax_id in duplicates:
        rows.pop(tax_id, None)   # 同統編多列無法確定是哪一列
    if not header_ok:
        raise ContractError('公會費用比率表欄位已變更')
    if len(rows) < MIN_ROWS:
        raise ContractError('公會費用比率筆數過少')
    return rows


def fetch_year(year, **kwargs):
    return parse(fetch_page(year, **kwargs))
