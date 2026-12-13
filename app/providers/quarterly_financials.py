"""Quarterly income statements for the whole market from MOPS t163sb04.

One request covers one market and one fiscal quarter (~1,000 companies). The
page reports year-to-date cumulative amounts in NT$ thousands, split into
industry tables (general, banks, insurance, securities, holding companies,
other). Only columns with an unambiguous meaning are kept; a missing column is
None, never zero. Single-quarter values are derived later from cumulatives.
"""
from app.providers import mops_bulk as mb

SEASON_LABEL = {'01': '第一季', '02': '第二季', '03': '第三季', '04': '第四季'}
COLUMNS = {
    'revenue': ('營業收入', '收益', '淨收益', '收入'),
    'gross_profit': ('營業毛利（毛損）淨額', '營業毛利（毛損）'),
    'operating_income': ('營業利益（損失）', '營業利益'),
    'net_income': ('本期淨利（淨損）', '本期稅後淨利（淨損）', '繼續營業單位本期純益（純損）'),
    'net_income_parent': ('淨利（淨損）歸屬於母公司業主', '淨利（損）歸屬於母公司業主'),
    'eps': ('基本每股盈餘（元）', '基本每股盈餘'),
}
GENERAL_MARKERS = ('營業收入', '營業成本')


def parse(html, market, year, season):
    """{code: {field: float|None, 'sector': 'general'|'other'}} of cumulative values."""
    caption = mb._caption(html)
    if mb.MARKET_LABEL[market] + '公司' + SEASON_LABEL[season] + '資料' not in caption:
        raise mb.ContractError('Quarterly caption mismatch')
    if '單位:新台幣仟元' not in caption:
        raise mb.ContractError('Quarterly unit missing')
    out = {}
    for row in mb.records(html):
        code = mb._code(row.get(mb.clean('公司代號'), ''))
        if code is None or not mb.CODE.fullmatch(code):
            continue
        if code in out:
            raise mb.ContractError('Duplicate company in quarterly summary')
        general = all(mb.clean(m) in row for m in GENERAL_MARKERS)
        values = {'sector': 'general' if general else 'other'}
        for field, names in COLUMNS.items():
            if field == 'gross_profit' and not general:
                values[field] = None  # banks and insurers have no comparable gross margin
                continue
            column = next((mb.clean(n) for n in names if mb.clean(n) in row), None)
            values[field] = mb.number(row[column]) if column else None
        if values['eps'] is None and values['net_income'] is None:
            continue
        out[code] = values
    if len(out) < 100:
        raise mb.ContractError('Too few companies in quarterly summary')
    return out


def snapshot_key(market, year, season):
    return f'financials:quarterly:{market}:{year}Q{int(season)}'
