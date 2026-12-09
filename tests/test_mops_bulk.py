"""MOPS all-market summary parsing and fill-only merge (HTML shaped like the live pages)."""
import time
from contextlib import contextmanager
from datetime import date

import pytest

from app.providers import mops_bulk as mb
from jobs import refresh_mops_bulk as job

INCOME = """<html><body><table><tr><td>上市公司第四季資料</td></tr><tr><td>註1：依證券交易法...</td></tr></table>
<table class='hasBorder'>
<tr class='tblHead'><th>公司<br>代號</th><th>公司名稱</th><th>營業收入</th><th>營業成本</th><th>基本每股盈餘（元）</th></tr>
<tr class='even'><td>1101</td><td>台泥</td><td>154,606,511</td><td>121,878,486</td><td>1.45</td></tr>
<tr class='odd'><td>2330</td><td>台積電</td><td>2,894,307,699</td><td>1,1,1</td><td>45.25</td></tr>
<tr class='tblHead'><th>公司<br>代號</th><th>公司名稱</th><th>營業收入</th><th>營業成本</th><th>基本每股盈餘（元）</th></tr>
<tr class='even'><td>1409</td><td>新纖</td><td>--</td><td>--</td><td>-0.12</td></tr>
</table>
<table class='hasBorder'>
<tr class='tblHead'><th>公司代號</th><th>公司名稱</th><th>利息淨收益</th><th>基本每股盈餘（元）</th></tr>
<tr><td>2801</td><td>彰銀</td><td>22,964,580</td><td>1.33</td></tr>
</table></body></html>""".replace('1,1,1', '1,000')

RATIOS = """<html><body><table><tr><td>上櫃公司113年度</td></tr></table><table>
<tr class='tblHead'><th rowspan='2'>公司<br>代號</th><th rowspan='2'>公司簡稱</th><th colspan='2'>財務結構</th><th colspan='3'>獲利能力</th></tr>
<tr class='tblHead'><th>負債佔資<br>產比率(%)</th><th>流動比率<br>(%)</th><th>權益報<br>酬率(%)</th><th>純益率(%)</th><th>每股盈餘(元)</th></tr>
<tr class='even'><td>6488</td><td>環球晶</td><td> 48.1</td><td>200.7</td><td> 6.75</td><td>10.11</td><td> 13.92</td></tr>
<tr class='odd'><td>1259</td><td>安心</td><td>38.37</td><td>NA</td><td>NA</td><td>NA</td><td>-1.20</td></tr>
</table></body></html>"""

DIV_HEAD = """<tr class='tblHead'><th rowspan='2'>公司代號\t\t名稱</th><th rowspan='2'>決議（擬議）進度</th><th rowspan='2'>股利所屬 年(季)度</th>
<th rowspan='2'>股利所屬 期間</th><th rowspan='2'>期別</th><th colspan='3'>股東配發內容</th><th rowspan='2'>備註</th></tr>
<tr class='tblHead'><th>盈餘分配<br>之現金股利<br>(元/股)</th><th>法定盈餘公積發放之現金(元/股)</th><th>資本公積發放之現金(元/股)</th></tr>"""


def div_row(code, progress, period, a, b='0.0', c='0.0'):
    return f"<tr><td>{code}</td><td>{progress}</td><td>x</td><td>{period}</td><td>1</td><td>{a}</td><td>{b}</td><td>{c}</td><td></td></tr>"


def dividends(*rows):
    return "<html><body><center>股利分派情形</center><table>" + DIV_HEAD + ''.join(rows) + "</table></body></html>"


def test_income_parses_eps_and_revenue_across_industry_tables():
    out = mb.parse_income(INCOME, 'sii', 2024)
    assert out['2330'] == {'eps': 45.25, 'revenue_thousand': 2894307699.0}
    assert out['1409'] == {'eps': -0.12, 'revenue_thousand': None}
    assert out['2801'] == {'eps': 1.33, 'revenue_thousand': None}  # banks have no 營業收入


def test_income_rejects_wrong_market_caption():
    with pytest.raises(mb.ContractError):
        mb.parse_income(INCOME, 'otc', 2024)


def test_ratios_resolve_two_level_header():
    out = mb.parse_ratios(RATIOS, 'otc', 2024)
    assert out['6488'] == {'roe_pct': 6.75, 'eps': 13.92}
    assert out['1259']['roe_pct'] is None
    with pytest.raises(mb.ContractError):
        mb.parse_ratios(RATIOS, 'otc', 2023)  # year caption must match the request


def test_width_mismatch_is_contract_error():
    bad = RATIOS.replace('<td> 13.92</td>', '')
    with pytest.raises(mb.ContractError):
        mb.parse_ratios(bad, 'otc', 2024)


def test_invalid_number_is_contract_error():
    with pytest.raises(mb.ContractError):
        mb.number('12a')
    assert mb.number(' -1,234.5 ') == -1234.5 and mb.number('--') is None


def test_dividends_resolved_only_and_preferred_excluded():
    html = dividends(
        div_row('1101 - 台泥', '股東會確認', '112/01/01~112/12/31', '1.00000000'),
        div_row('1101B - 台泥乙特', '股東會確認', '112/01/01~112/12/31', '1.76'),
        div_row('2330 - 台積電', '董事會決議', '113/01/01~113/03/31', '4.0'),
        div_row('2330 - 台積電', '董事會決議', '113/04/01~113/06/30', '4.0'),
        div_row('2330 - 台積電', '董事會決議', '113/07/01~113/09/30', '4.5'),
        div_row('2330 - 台積電', '董事會決議', '113/10/01~113/12/31', '4.5'),
        div_row('2002 - 中鋼', '董事會決議', '112/01/01~112/12/31', '0.35'),  # annual needs AGM
    )
    items = mb.parse_dividends(html, 'sii')
    assert {i['code'] for i in items} == {'1101', '2330'}
    years = mb.fiscal_year_dividends(items)
    assert years['1101'][2023]['cash_per_share'] == 1.0
    assert years['2330'][2024]['cash_per_share'] == 17.0
    assert len(years['2330'][2024]['periods']) == 4


def test_fiscal_year_requires_complete_tiling_and_consistent_duplicates():
    html = dividends(
        div_row('2330 - 台積電', '董事會決議', '113/01/01~113/03/31', '4.0'),
        div_row('2330 - 台積電', '董事會決議', '113/07/01~113/09/30', '4.5'),
        div_row('2330 - 台積電', '董事會決議', '113/10/01~113/12/31', '4.5'),
        div_row('2412 - 中華電', '股東會確認', '112/01/01~112/12/31', '4.7'),
        div_row('2412 - 中華電', '股東會決議', '112/01/01~112/12/31', '4.8'),
        div_row('1216 - 統一', '董事會決議', '112/01/01~112/06/30', '1.0'),
        div_row('1216 - 統一', '董事會決議', '112/07/01~112/12/31', '0.5', '0.2'),
    )
    years = mb.fiscal_year_dividends(mb.parse_dividends(html, 'sii'))
    assert '2330' not in years          # Q2 missing
    assert '2412' not in years          # conflicting duplicates
    assert years['1216'][2023]['cash_per_share'] == 1.7


def test_security_page_is_blocked():
    with pytest.raises(mb.SourceBlocked):
        mb.check_blocked('因為安全性考量，您所執行的頁面無法呈現。FOR SECURITY REASONS')


def test_form_is_allowlisted():
    assert mb.form_for('t163sb04', 'otc', 2024)['year'] == '113'
    assert mb.form_for('t05st09sub', 'sii', 2025)['YEAR'] == '114'
    with pytest.raises(ValueError):
        mb.form_for('t163sb04', 'rotc', 2024)


class FakeDB(dict):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.lease_free = True

    def db(self):
        @contextmanager
        def leased(key, seconds):
            yield self.lease_free
        return {'get': lambda k, d=None: self.get(k, d), 'get_many': lambda keys: {k: self[k] for k in keys if k in self},
                'put': self.__setitem__, 'put_many': self.update, 'leased': leased}


def fake_fetch(pages):
    def fetch(report, market, year):
        return pages.get((report, market, year), '')
    return fetch


def test_job_fills_absent_fields_and_never_overwrites_existing():
    today = date(2025, 12, 9)
    store = FakeDB({'financial:official:2330.TW': {'rows': {'2024': {
        'eps': 45.25, 'field_sources': {'eps': {'provenance': 'MOPSFIN_annual'}}}}}})
    pages = {('t163sb04', 'sii', 2024): INCOME, ('t51sb02', 'otc', 2024): RATIOS}
    result = job.run(db=store.db(), fetch=fake_fetch(pages), today=today, now=1e9,
                     allowed={'2330.TW', '1101.TW', '6488.TWO'}, sleep=lambda s: None)
    rows = store['financial:official:2330.TW']['rows']['2024']
    assert rows['eps'] == 45.25 and rows['field_sources']['eps']['provenance'] == 'MOPSFIN_annual'
    assert rows['revenue'] == 2894307699000.0
    assert rows['field_sources']['revenue']['basis'] == 'reported_Q4_year_to_date'
    assert store['financial:official:6488.TWO']['rows']['2024']['roe_pct'] == 6.75
    assert 'financial:official:2801.TW' not in store   # outside verified universe
    assert result['outside_universe'] >= 1
    # Pages that came back empty are contract failures, retried later; not fatal.
    assert result['state'] == 'partial'
    assert store[job.STATE_KEY]['t163sb04|sii|2024']['status'] == 'ok'


def test_job_counts_disagreement_without_overwriting():
    store = FakeDB({'financial:official:1101.TW': {'rows': {'2024': {
        'eps': 9.99, 'field_sources': {'eps': {'provenance': 'MOPSFIN_annual'}}}}}})
    result = job.run(db=store.db(), fetch=fake_fetch({('t163sb04', 'sii', 2024): INCOME}), today=date(2025, 12, 9),
                     now=1e9, allowed={'1101.TW'}, sleep=lambda s: None, max_requests=1)
    assert store['financial:official:1101.TW']['rows']['2024']['eps'] == 9.99
    assert result['written']['mismatches'] == {'eps': 1}


def test_job_dividend_years_need_both_announcement_years():
    today = date(2025, 12, 9)
    y2024 = dividends(div_row('2330 - 台積電', '董事會決議', '113/01/01~113/03/31', '4.0'),
                      div_row('2330 - 台積電', '董事會決議', '113/04/01~113/06/30', '4.0'),
                      div_row('2330 - 台積電', '董事會決議', '113/07/01~113/09/30', '4.5'))
    y2025 = dividends(div_row('2330 - 台積電', '董事會決議', '113/10/01~113/12/31', '4.5'),
                      div_row('1101 - 台泥', '股東會確認', '113/01/01~113/12/31', '1.0'))
    pages = {('t05st09sub', 'sii', 2024): y2024, ('t05st09sub', 'sii', 2025): y2025}
    store = FakeDB()
    job.run(db=store.db(), fetch=fake_fetch(pages), today=today, now=1e9,
            allowed={'2330.TW', '1101.TW'}, sleep=lambda s: None)
    row = store['financial:official:2330.TW']['rows']['2024']
    assert row['cash_dividend_per_share'] == 17.0
    assert row['field_sources']['cash_dividend_per_share']['basis'] == 'resolved_cash_dividend_for_fiscal_year'
    assert store['financial:official:1101.TW']['rows']['2024']['cash_dividend_per_share'] == 1.0


def test_job_blocked_source_cools_down_and_stops():
    def fetch(report, market, year):
        raise mb.SourceBlocked('MOPS security page')
    store = FakeDB()
    result = job.run(db=store.db(), fetch=fetch, today=date(2025, 12, 9), now=1e9,
                     allowed={'2330.TW'}, sleep=lambda s: None)
    assert result['state'] == 'cooldown' and result['requests'] == 1
    again = job.run(db=store.db(), fetch=fetch, today=date(2025, 12, 9), now=1e9 + 60,
                    allowed={'2330.TW'}, sleep=lambda s: None)
    assert again['state'] == 'cooldown' and again['requests'] == 0


def test_job_skips_fresh_reports_and_respects_lease():
    store = FakeDB()
    pages = {('t163sb04', 'sii', 2024): INCOME}
    job.run(db=store.db(), fetch=fake_fetch(pages), today=date(2025, 12, 9), now=1e9,
            allowed={'2330.TW'}, sleep=lambda s: None)
    calls = []
    job.run(db=store.db(), fetch=lambda *a: calls.append(a) or '', today=date(2025, 12, 9), now=1e9 + 3600,
            allowed={'2330.TW'}, sleep=lambda s: None)
    assert ('t163sb04', 'sii', 2024) not in calls
    store.lease_free = False
    assert job.run(db=store.db(), fetch=fake_fetch(pages), today=date(2025, 12, 9), now=1e9 + 7200,
                   allowed={'2330.TW'}, sleep=lambda s: None)['state'] == 'busy'


def test_unverified_universe_writes_nothing():
    store = FakeDB()
    result = job.run(db=store.db(), fetch=fake_fetch({}), today=date(2025, 12, 9), now=1e9,
                     allowed=set(), sleep=lambda s: None)
    assert result['state'] == 'blocked_unverified_universe' and not store
