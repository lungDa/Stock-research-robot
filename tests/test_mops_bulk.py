"""MOPS all-market summary parsing and fill-only merge (HTML shaped like the live pages)."""
import time
from contextlib import contextmanager
from datetime import date

import pytest

from app.providers import mops_bulk as mb
from jobs import refresh_mops_bulk as job

INCOME = """<html><body><table><tr><td>上市公司第四季資料</td></tr><tr><td>註1：依證券交易法...</td></tr></table>
<table><tr><td>單位：新台幣仟元</td></tr></table>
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
<th rowspan='2'>股利所屬 期間</th><th rowspan='2'>期別</th><th rowspan='2'>董事會決議<br>（擬議）股<br>利分派日</th><th rowspan='2'>股東會<br>日期</th>
<th colspan='3'>股東配發內容</th><th rowspan='2'>備註</th></tr>
<tr class='tblHead'><th>盈餘分配<br>之現金股利<br>(元/股)</th><th>法定盈餘公積發放之現金(元/股)</th><th>資本公積發放之現金(元/股)</th></tr>"""


def div_row(code, progress, period, a, b='0.0', c='0.0', agm=None):
    if agm is None:
        agm = '不適用' if progress.startswith('董事會') else '114/05/21'
    return (f"<tr><td>{code}</td><td>{progress}</td><td>x</td><td>{period}</td><td>1</td><td>114/02/12</td>"
            f"<td>{agm}</td><td>{a}</td><td>{b}</td><td>{c}</td><td></td></tr>")


def dividends(*rows, year=113, filler=True):
    pad = ''.join(div_row(f'{c} - X', '股東會確認', f'{year}/01/01~{year}/12/31', '1.0') for c in FILLER) if filler else ''
    return (f"<html><body><center>股利分派情形彙總表 股利所屬年度:{year}</center><table>" + DIV_HEAD
            + ''.join(rows) + pad + "</table></body></html>")


def test_income_parses_eps_and_revenue_across_industry_tables():
    out = mb.parse_income(INCOME, 'sii', 2024)
    assert out['2330'] == {'eps': 45.25, 'revenue_thousand': 2894307699.0}
    assert out['1409'] == {'eps': -0.12, 'revenue_thousand': None}
    assert out['2801'] == {'eps': 1.33, 'revenue_thousand': None}  # banks have no 營業收入


FILLER = range(9000, 9250)


def income_page(market='sii', eps_2330='45.25'):
    page = INCOME.replace('<td>45.25</td>', f'<td>{eps_2330}</td>')
    if market == 'otc':
        page = page.replace('上市公司', '上櫃公司')
    rows = ''.join(f"<tr><td>{c}</td><td>X</td><td>1,000</td><td>500</td><td>1.00</td></tr>" for c in FILLER)
    return page.replace('</table></body></html>', '</table><table><tr class="tblHead"><th>公司代號</th><th>公司名稱</th>'
                        '<th>營業收入</th><th>營業成本</th><th>基本每股盈餘（元）</th></tr>' + rows + '</table></body></html>')


def ratio_page(market='sii', year=2024, extra=''):
    label = '上市' if market == 'sii' else '上櫃'
    rows = ''.join(f"<tr><td>{c}</td><td>X</td><td>1</td><td>1</td><td>5.0</td><td>1</td><td>1.00</td></tr>" for c in FILLER)
    return (RATIOS.replace('上櫃公司113年度', f'{label}公司{year - 1911}年度')
            .replace('</table></body></html>', rows + extra + '</table></body></html>'))


def test_income_year_is_bound_by_ratio_agreement():
    income = mb.parse_income(income_page(), 'sii', 2024)
    assert mb.year_verified(income, mb.parse_ratios(ratio_page(), 'sii', 2024))[0]
    shifted = ratio_page().replace('<td>1.00</td></tr>', '<td>2.00</td></tr>')
    assert not mb.year_verified(income, mb.parse_ratios(shifted, 'sii', 2024))[0]


def test_income_requires_thousand_unit():
    with pytest.raises(mb.ContractError):
        mb.parse_income(INCOME.replace('單位：新台幣仟元', ''), 'sii', 2024)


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


def test_dividends_final_only_preferred_excluded():
    html = dividends(
        div_row('1101 - 台泥', '股東會確認', '113/01/01~113/12/31', '1.00000000'),
        div_row('1101B - 台泥乙特', '股東會確認', '113/01/01~113/12/31', '1.76'),
        div_row('2330 - 台積電', '董事會決議', '113/01/01~113/03/31', '4.0'),
        div_row('2330 - 台積電', '董事會決議', '113/04/01~113/06/30', '4.0'),
        div_row('2330 - 台積電', '董事會決議', '113/07/01~113/09/30', '4.5'),
        div_row('2330 - 台積電', '董事會決議', '113/10/01~113/12/31', '4.5'),
        div_row('2002 - 中鋼', '董事會決議', '113/01/01~113/12/31', '0.35', agm='114/06/20'),  # needs AGM
        div_row('2412 - 中華電', '董事會擬議', '113/01/01~113/12/31', '4.7'),
        div_row('2884 - 玉山金', '現金股利經董事會決議、增資配股經股東會確認', '113/01/01~113/12/31', '0.5', '0.1'),
        filler=False)
    parsed = mb.parse_dividends(html, 'sii', 2024)
    assert {i['code'] for i in parsed['items']} == {'1101', '2330', '2884'}
    years = mb.fiscal_year_dividends(parsed, 2024)
    assert years['1101']['cash_per_share'] == 1.0
    assert years['2330']['cash_per_share'] == 17.0 and len(years['2330']['periods']) == 4
    assert years['2884']['cash_per_share'] == 0.6


def test_dividend_caption_must_match_fiscal_year():
    with pytest.raises(mb.ContractError):
        mb.parse_dividends(dividends(div_row('1101 - 台泥', '股東會確認', '112/01/01~112/12/31', '1'), year=112),
                           'sii', 2024)


def test_fiscal_year_requires_known_tiling_and_consistent_duplicates():
    html = dividends(
        div_row('2330 - 台積電', '董事會決議', '113/01/01~113/03/31', '4.0'),
        div_row('2330 - 台積電', '董事會決議', '113/07/01~113/09/30', '4.5'),
        div_row('2330 - 台積電', '董事會決議', '113/10/01~113/12/31', '4.5'),
        div_row('2412 - 中華電', '股東會確認', '113/01/01~113/12/31', '4.7'),
        div_row('2412 - 中華電', '股東會決議', '113/01/01~113/12/31', '4.8'),
        div_row('1216 - 統一', '董事會決議', '113/01/01~113/06/30', '1.0'),
        div_row('1216 - 統一', '董事會決議', '113/07/01~113/12/31', '0.5', '0.2'),
        div_row('1234 - 黑松', '董事會決議', '113/01/01~113/01/01', '1'),
        div_row('1234 - 黑松', '董事會決議', '113/01/02~113/12/31', '2'),
        div_row('1301 - 台塑', '股東會確認', '113/01/01~113/12/31', '--'),
        div_row('1303 - 南亞', '股東會確認', '113/01/01~113/12/31', '1.0'),
        div_row('1303 - 南亞', '股東會確認', '113/01/01~113/12/31', '1.0'),
    )
    parsed = mb.parse_dividends(html, 'sii', 2024)
    years = mb.fiscal_year_dividends(parsed, 2024)
    assert '2330' not in years          # Q2 missing
    assert '2412' not in years          # conflicting duplicates
    assert '1234' not in years          # not annual / halves / quarters
    assert '1301' not in years and '1301' in parsed['rejected']  # blank component is not zero
    assert years['1216']['cash_per_share'] == 1.7
    assert years['1303']['cash_per_share'] == 1.0   # identical duplicate


def test_security_page_is_blocked():
    with pytest.raises(mb.SourceBlocked):
        mb.check_blocked('因為安全性考量，您所執行的頁面無法呈現。FOR SECURITY REASONS')


def test_form_is_allowlisted():
    assert mb.form_for('t163sb04', 'otc', 2024)['year'] == '113'
    assert mb.form_for('t05st09sub', 'sii', 2025)['YEAR'] == '114'
    with pytest.raises(ValueError):
        mb.form_for('t163sb04', 'rotc', 2024)


def universe(*symbols):
    return set(symbols) | {f'{c}.TW' for c in FILLER} | {f'{c}.TWO' for c in FILLER}


class FakeDB(dict):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.lease_free = True
        self.renewable = True
        self.committable = True

    def db(self):
        @contextmanager
        def leased(key, seconds):
            yield self.lease_free
        @contextmanager
        def owned_lease(key, seconds):
            yield 'owner' if self.lease_free else None
        return {'get': lambda k, d=None: self.get(k, d), 'get_many': lambda keys: {k: self[k] for k in keys if k in self},
                'put': self.__setitem__, 'put_many': self.update, 'leased': leased,
                'owned_lease': owned_lease, 'renew_lease': lambda key, owner, seconds: self.renewable,
                'put_many_leased': lambda docs, key, owner: self.committable and (self.update(docs) or True)}


def fake_fetch(pages):
    def fetch(report, market, year):
        return pages.get((report, market, year), '')
    return fetch


VERIFIED = {('t163sb04', 'sii', 2024): income_page(), ('t51sb02', 'sii', 2024): ratio_page()}


def test_job_ignores_income_whose_year_cannot_be_verified():
    store = FakeDB()
    result = job.run(db=store.db(), fetch=fake_fetch({('t163sb04', 'sii', 2024): income_page()}),
                     today=date(2025, 12, 9), now=1e9, allowed=universe('2330.TW'), sleep=lambda s: None)
    assert {'job': 't163sb04|sii|2024', 'error': 'pending_year_binding'} in result['failures']
    assert store[job.STATE_KEY]['t163sb04|sii|2024']['status'] == 'pending'
    assert 'financial:official:2330.TW' not in store


def test_job_fills_absent_fields_and_never_overwrites_existing():
    today = date(2025, 12, 9)
    store = FakeDB({'financial:official:2330.TW': {'rows': {'2024': {
        'eps': 45.25, 'field_sources': {'eps': {'provenance': 'MOPSFIN_annual'}}}}}})
    pages = {('t163sb04', 'sii', 2024): income_page(), ('t51sb02', 'sii', 2024): ratio_page(),
             ('t51sb02', 'otc', 2024): ratio_page('otc')}
    result = job.run(db=store.db(), fetch=fake_fetch(pages), today=today, now=1e9,
                     allowed=universe('2330.TW', '1101.TW', '6488.TWO'), sleep=lambda s: None)
    rows = store['financial:official:2330.TW']['rows']['2024']
    assert rows['eps'] == 45.25 and rows['field_sources']['eps']['provenance'] == 'MOPSFIN_annual'
    assert rows['revenue'] == 2894307699000.0
    assert rows['field_sources']['revenue']['basis'] == 'reported_Q4_year_to_date'
    assert store['financial:official:6488.TWO']['rows']['2024']['roe_pct'] == 6.75
    assert 'financial:official:2801.TW' not in store   # outside verified universe
    assert result['outside_universe'] >= 1
    assert result['state'] == 'partial' and result['contract_errors'] > 0
    assert store[job.STATE_KEY]['t163sb04|sii|2024']['status'] == 'ok'


def test_job_counts_disagreement_without_overwriting():
    store = FakeDB({'financial:official:1101.TW': {'rows': {'2024': {
        'eps': 9.99, 'field_sources': {'eps': {'provenance': 'MOPSFIN_annual'}}}}}})
    result = job.run(db=store.db(), fetch=fake_fetch(VERIFIED), today=date(2025, 12, 9),
                     now=1e9, allowed=universe('1101.TW'), sleep=lambda s: None, max_requests=2)
    assert store['financial:official:1101.TW']['rows']['2024']['eps'] == 9.99
    assert result['written']['mismatches'] == {'eps': 1}


def test_job_skips_foreign_currency_rows():
    store = FakeDB({'financial:official:1101.TW': {'rows': {'2024': {'currency': 'USD', 'roe_pct': 1}}}})
    result = job.run(db=store.db(), fetch=fake_fetch(VERIFIED), today=date(2025, 12, 9),
                     now=1e9, allowed=universe('1101.TW'), sleep=lambda s: None, max_requests=2)
    assert 'eps' not in store['financial:official:1101.TW']['rows']['2024']
    assert result['written']['incomparable'] >= 1


def test_job_dividends_written_revised_and_retracted():
    today = date(2025, 12, 9)
    first = dividends(*[div_row('2330 - 台積電', '董事會決議', p, v) for p, v in (
        ('113/01/01~113/03/31', '4.0'), ('113/04/01~113/06/30', '4.0'),
        ('113/07/01~113/09/30', '4.5'), ('113/10/01~113/12/31', '4.5'))],
        div_row('1101 - 台泥', '股東會確認', '113/01/01~113/12/31', '1.0'))
    store = FakeDB()
    job.run(db=store.db(), fetch=fake_fetch({('t05st09sub', 'sii', 2024): first}), today=today, now=1e9,
            allowed=universe('2330.TW', '1101.TW'), sleep=lambda s: None)
    row = store['financial:official:2330.TW']['rows']['2024']
    assert row['cash_dividend_per_share'] == 17.0
    assert row['field_sources']['cash_dividend_per_share']['basis'] == 'resolved_cash_dividend_for_fiscal_year'
    assert store['financial:official:1101.TW']['rows']['2024']['cash_dividend_per_share'] == 1.0
    # Thirty days later 1101's row now conflicts: our earlier value is withdrawn.
    second = dividends(div_row('1101 - 台泥', '股東會確認', '113/01/01~113/12/31', '1.0'),
                       div_row('1101 - 台泥', '股東會決議', '113/01/01~113/12/31', '1.2'))
    result = job.run(db=store.db(), fetch=fake_fetch({('t05st09sub', 'sii', 2024): second}), today=today,
                     now=1e9 + 31 * 86400, allowed=universe('2330.TW', '1101.TW'), sleep=lambda s: None)
    assert 'cash_dividend_per_share' not in store['financial:official:1101.TW']['rows']['2024']
    assert 'cash_dividend_per_share' not in store['financial:official:2330.TW']['rows']['2024']
    assert result['written']['retracted'] == 2


def test_job_never_retracts_other_sources():
    store = FakeDB({'financial:official:1101.TW': {'rows': {'2024': {
        'cash_dividend_per_share': 1.0, 'field_sources': {'cash_dividend_per_share': {'provenance': 'user_import'}}}}}})
    job.run(db=store.db(), fetch=fake_fetch({('t05st09sub', 'sii', 2024): dividends()}), today=date(2025, 12, 9),
            now=1e9, allowed=universe('1101.TW'), sleep=lambda s: None)
    assert store['financial:official:1101.TW']['rows']['2024']['cash_dividend_per_share'] == 1.0


def test_failed_refetch_keeps_last_good_snapshot():
    store = FakeDB()
    job.run(db=store.db(), fetch=fake_fetch(VERIFIED), today=date(2025, 12, 9),
            now=1e9, allowed=universe('2330.TW'), sleep=lambda s: None)
    key = job.SNAPSHOT_KEY.format(report='t163sb04', market='sii', year=2024)
    before = store[key]
    job.run(db=store.db(), fetch=fake_fetch({}), today=date(2025, 12, 9), now=1e9 + 40 * 86400,
            allowed=universe('2330.TW'), sleep=lambda s: None)
    assert store[key] == before
    assert store['financial:official:2330.TW']['rows']['2024']['eps'] == 45.25


def test_job_blocked_source_cools_down_and_stops():
    def fetch(report, market, year):
        raise mb.SourceBlocked('MOPS security page')
    store = FakeDB()
    result = job.run(db=store.db(), fetch=fetch, today=date(2025, 12, 9), now=1e9,
                     allowed=universe('2330.TW'), sleep=lambda s: None)
    assert result['state'] == 'cooldown' and result['requests'] == 1
    again = job.run(db=store.db(), fetch=fetch, today=date(2025, 12, 9), now=1e9 + 60,
                    allowed=universe('2330.TW'), sleep=lambda s: None)
    assert again['state'] == 'cooldown' and again['requests'] == 0


def test_job_skips_fresh_reports_and_respects_leases():
    store = FakeDB()
    pages = VERIFIED
    job.run(db=store.db(), fetch=fake_fetch(pages), today=date(2025, 12, 9), now=1e9,
            allowed=universe('2330.TW'), sleep=lambda s: None)
    calls = []
    job.run(db=store.db(), fetch=lambda *a: calls.append(a) or '', today=date(2025, 12, 9), now=1e9 + 7 * 3600,
            allowed=universe('2330.TW'), sleep=lambda s: None)
    assert ('t163sb04', 'sii', 2024) not in calls and ('t163sb04', 'sii', 2023) in calls
    store.lease_free = False
    assert job.run(db=store.db(), fetch=fake_fetch(pages), today=date(2025, 12, 9), now=1e9 + 7200,
                   allowed=universe('2330.TW'), sleep=lambda s: None)['state'] == 'busy'


def test_write_waits_for_shared_financial_lease():
    store = FakeDB()
    db = store.db()

    @contextmanager
    def owned_lease(key, seconds):
        yield None
    db['owned_lease'] = owned_lease
    result = job.run(db=db, fetch=fake_fetch(VERIFIED), today=date(2025, 12, 9),
                     now=1e9, allowed=universe('2330.TW'), sleep=lambda s: None, max_requests=2)
    assert result['written'] == 'deferred_busy' and 'financial:official:2330.TW' not in store
    assert job.SNAPSHOT_KEY.format(report='t163sb04', market='sii', year=2024) in store


def test_plan_covers_six_income_years_and_ten_dividend_years():
    jobs = job.plan(2026)
    assert {y for r, m, y in jobs if r == 't163sb04'} == set(range(2020, 2026))
    assert {y for r, m, y in jobs if r == 't05st09sub'} == set(range(2016, 2026))
    assert {y for r, m, y in jobs if r == 'tifrs'} == set(range(2021, 2026))
    assert {(m, y) for r, m, y in jobs if r == 'close'} == {(m, y) for m in ('sii', 'otc') for y in range(2021, 2026)}
    assert len(jobs) == 2 * (6 * 2 + 10) + 5 + 10


def test_unverified_universe_writes_nothing():
    store = FakeDB()
    result = job.run(db=store.db(), fetch=fake_fetch({}), today=date(2025, 12, 9), now=1e9,
                     allowed=set(), sleep=lambda s: None)
    assert result['state'] == 'blocked_unverified_universe' and not store


def _bulk_doc(years, dividend_years):
    rows = {}
    for y in years:
        rows[str(y)] = {}
        for field, value, unit, basis, report in (
                ('eps', 5.0, 'TWD_PER_SHARE', 'reported_full_year_EPS; cumulative_Q4', 't163sb04'),
                ('revenue', 1000.0 * (1.1 ** (y - years[0])), 'TWD', 'reported_Q4_year_to_date', 't163sb04'),
                ('roe_pct', 12.0, 'PERCENT_POINTS', 'reported_annual_financial_analysis_ROE', 't51sb02')):
            meta = job.source(report, y, unit, basis, '2026-12-09', market='sii')
            rows[str(y)][field] = value
            rows[str(y)].setdefault('field_sources', {})[field] = meta
    for y in dividend_years:
        row = rows.setdefault(str(y), {})
        row['cash_dividend_per_share'] = 2.0
        row.setdefault('field_sources', {})['cash_dividend_per_share'] = job.source(
            't05st09sub', y, 'TWD_PER_SHARE', 'resolved_cash_dividend_for_fiscal_year', '2026-12-09')
    return {'rows': rows}


def test_adapter_counts_bulk_fields_toward_six_factor_coverage():
    from app.services.v26_coverage_adapter import from_documents
    doc = _bulk_doc(list(range(2020, 2026)), list(range(2016, 2026)))
    result = from_documents('2330.TW', {'financial:official:2330.TW': doc}, current_year=2026)
    missing = result['missing_years']
    assert missing['eps'] == [] and missing['roe_pct'] == []
    assert missing['revenue_cagr'] == [] and missing['cash_dividend_years'] == []
    assert missing['fcf'] and missing['cash_yield_pct']      # still need other sources
    assert result['complete_items'] == 5 + 5 + 1 + 10


def test_annual_rows_fill_revenue_and_dividends_without_overriding_personal():
    from app.services.multifactor import annual_rows, value_for
    doc = _bulk_doc(list(range(2020, 2026)), list(range(2016, 2026)))
    personal = {'2025': {'revenue': 1.0, 'source_url': 'https://example.test', 'as_of': '2026-01-01'}}
    docs = {'financial:official:2330.TW': doc, 'annual:u1:2330.TW': personal}
    rows = annual_rows('u1', '2330.TW', documents=docs)
    assert rows['2024']['cash_dividend_per_share'] == 2.0
    assert rows['2024']['revenue'] == doc['rows']['2024']['revenue']
    assert rows['2025']['revenue'] == 1.0                     # personal value wins
    assert value_for({}, rows, 'dividend_streak', 10, date(2026, 12, 9)) == 10


def test_write_stops_before_shared_lease_lapses():
    ticks = iter(range(0, 10000, 100))
    updates = {f'{c}.TW': {2024: {'eps': (1.0, job.source('t163sb04', 2024, 'TWD_PER_SHARE', 'b', 'x'))}}
               for c in range(1000, 1200)}
    store = FakeDB()
    out = job.write(updates, {}, set(updates), store.db(), seconds=150, clock=lambda: next(ticks))
    assert out['complete'] is False and 0 < out['documents_written'] < 200


TSMC_2024 = [div_row('2330 - 台積電', '董事會決議', p, v) for p, v in (
    ('113/01/01~113/03/31', '4.0'), ('113/04/01~113/06/30', '4.0'),
    ('113/07/01~113/09/30', '4.5'), ('113/10/01~113/12/31', '4.5'))]


def _seed_dividends(store):
    job.run(db=store.db(), fetch=fake_fetch({('t05st09sub', 'sii', 2024): dividends(*TSMC_2024)}),
            today=date(2025, 12, 9), now=1e9, allowed=universe('2330.TW'), sleep=lambda s: None)
    assert store['financial:official:2330.TW']['rows']['2024']['cash_dividend_per_share'] == 17.0


def test_form_queries_dividends_by_fiscal_year():
    assert mb.form_for('t05st09sub', 'sii', 2024)['qryType'] == '2'


def test_foreign_market_dividend_page_is_rejected_and_retracts_nothing():
    store = FakeDB()
    _seed_dividends(store)
    foreign = dividends(*[div_row(f'{c} - Y', '股東會確認', '113/01/01~113/12/31', '1.0') for c in range(5000, 5300)],
                        filler=False)
    result = job.run(db=store.db(), fetch=fake_fetch({('t05st09sub', 'sii', 2024): foreign}),
                     today=date(2025, 12, 9), now=1e9 + 31 * 86400, allowed=universe('2330.TW'), sleep=lambda s: None)
    assert any(f.get('detail') == 'companies do not match the market registry' for f in result['failures'])
    assert store['financial:official:2330.TW']['rows']['2024']['cash_dividend_per_share'] == 17.0


def test_shrunken_dividend_page_is_rejected():
    store = FakeDB()
    _seed_dividends(store)
    partial = dividends(*[div_row(f'{c} - X', '股東會確認', '113/01/01~113/12/31', '1.0') for c in range(9000, 9200)],
                        filler=False)
    result = job.run(db=store.db(), fetch=fake_fetch({('t05st09sub', 'sii', 2024): partial}),
                     today=date(2025, 12, 9), now=1e9 + 31 * 86400, allowed=universe('2330.TW'), sleep=lambda s: None)
    assert any(f.get('detail') == 'page shrank against the previous snapshot' for f in result['failures'])
    assert store['financial:official:2330.TW']['rows']['2024']['cash_dividend_per_share'] == 17.0


def test_agm_final_needs_a_valid_meeting_date_after_the_period():
    html = dividends(div_row('1101 - 台泥', '股東會確認', '113/01/01~113/12/31', '1.0', agm=''),
                     div_row('1102 - 亞泥', '股東會確認', '113/01/01~113/12/31', '1.0', agm='113/05/01'),
                     div_row('1103 - 嘉泥', '股東會決議', '113/01/01~113/12/31', '1.0', agm='114/06/30'),
                     filler=False)
    parsed = mb.parse_dividends(html, 'sii', 2024)
    assert set(parsed['rejected']) == {'1101', '1102'}
    assert set(mb.fiscal_year_dividends(parsed, 2024)) == {'1103'}


def test_dividend_year_caption_is_exact():
    html = dividends(div_row('1101 - 台泥', '股東會確認', '113/01/01~113/12/31', '1.0'), filler=False)
    with pytest.raises(mb.ContractError):
        mb.parse_dividends(html.replace('股利所屬年度:113', '股利所屬年度:1131'), 'sii', 2024)


def test_unbound_income_refetch_keeps_last_verified_snapshot():
    store = FakeDB()
    job.run(db=store.db(), fetch=fake_fetch(VERIFIED), today=date(2025, 12, 9), now=1e9,
            allowed=universe('2330.TW'), sleep=lambda s: None)
    key = job.SNAPSHOT_KEY.format(report='t163sb04', market='sii', year=2024)
    before = store[key]
    wrong_year = income_page().replace('<td>1.00</td></tr>', '<td>3.00</td></tr>')
    pages = {('t163sb04', 'sii', 2024): wrong_year}
    result = job.run(db=store.db(), fetch=fake_fetch(pages), today=date(2025, 12, 9), now=1e9 + 4 * 86400,
                     allowed=universe('2330.TW'), sleep=lambda s: None)
    assert store[key] == before
    assert store[job.STATE_KEY]['t163sb04|sii|2024']['status'] == 'failed'
    assert result['contract_errors'] >= 1


def test_deferred_write_completes_next_run_without_refetch():
    store = FakeDB()
    db = store.db()

    @contextmanager
    def busy(key, seconds):
        yield None
    db['owned_lease'] = busy
    job.run(db=db, fetch=fake_fetch(VERIFIED), today=date(2025, 12, 9), now=1e9,
            allowed=universe('2330.TW'), sleep=lambda s: None, max_requests=2)
    assert 'financial:official:2330.TW' not in store
    calls = []
    job.run(db=store.db(), fetch=lambda *a: calls.append(a) or '', today=date(2025, 12, 9), now=1e9 + 60,
            allowed=universe('2330.TW'), sleep=lambda s: None, max_requests=0)
    assert not calls
    assert store['financial:official:2330.TW']['rows']['2024']['revenue'] == 2894307699000.0


def test_lost_lease_stops_writing_and_next_run_resumes_from_cursor():
    updates = {f'{c}.TW': {2024: {'eps': (1.0, job.source('t163sb04', 2024, 'TWD_PER_SHARE', 'b', 'x'))}}
               for c in range(1000, 1200)}
    store = FakeDB()
    grants = iter([True, False])
    first = job.write(updates, {}, set(updates), store.db(), renew=lambda: next(grants))
    assert first['complete'] is False and first['documents_written'] == 80
    assert store[job.CURSOR_KEY]['value'] == 80
    second = job.write(updates, {}, set(updates), store.db())
    assert second['complete'] is True and second['documents_written'] == 120
    assert all(f'financial:official:{c}.TW' in store for c in range(1000, 1200))


def test_foreign_currency_row_is_never_retracted_or_revised():
    store = FakeDB({'financial:official:2330.TW': {'rows': {'2024': {
        'currency': 'USD', 'cash_dividend_per_share': 9.0,
        'field_sources': {'cash_dividend_per_share': {'provenance': 'MOPS_bulk_t05st09'}}}}}})
    job.run(db=store.db(), fetch=fake_fetch({('t05st09sub', 'sii', 2024): dividends()}),
            today=date(2025, 12, 9), now=1e9, allowed=universe('2330.TW'), sleep=lambda s: None)
    assert store['financial:official:2330.TW']['rows']['2024']['cash_dividend_per_share'] == 9.0


def test_dividend_streak_prefers_paid_total_over_resolved_per_share():
    from app.services.multifactor import value_for
    resolved = {'cash_dividend_per_share': {'basis': 'resolved_cash_dividend_for_fiscal_year'}}
    rows = {str(y): {'cash_dividend_per_share': 1.0, 'field_sources': resolved} for y in range(2016, 2026)}
    rows['2023']['cash_dividends_paid'] = 0.0
    assert value_for({}, rows, 'dividend_streak', 10, date(2026, 12, 9)) == 2
    rows['2023'].pop('field_sources')          # a declared/personal per-share value keeps priority
    assert value_for({}, rows, 'dividend_streak', 10, date(2026, 12, 9)) == 10


def test_legacy_snapshots_without_schema_are_ignored():
    store = FakeDB({job.SNAPSHOT_KEY.format(report='t163sb04', market='sii', year=2024): {
                        'at': 1, 'as_of': '2025-01-01', 'data': {'2330': {'eps': 99.0, 'revenue_thousand': 1.0}}},
                    job.SNAPSHOT_KEY.format(report='t05st09sub', market='sii', year=2024): {
                        'at': 1, 'as_of': '2025-01-01', 'data': {'final': {}, 'rejected': []}}})
    result = job.run(db=store.db(), fetch=fake_fetch({('t05st09sub', 'sii', 2024): dividends(*TSMC_2024)}),
                     today=date(2025, 12, 9), now=1e9, allowed=universe('2330.TW'), sleep=lambda s: None)
    row = store['financial:official:2330.TW']['rows']['2024']
    assert 'eps' not in row and row['cash_dividend_per_share'] == 17.0
    assert result['contract_errors'] > 0      # other years had no pages in this fake


def test_commit_refused_after_lease_lapse_writes_nothing():
    store = FakeDB()
    store.committable = False
    result = job.run(db=store.db(), fetch=fake_fetch(VERIFIED), today=date(2025, 12, 9), now=1e9,
                     allowed=universe('2330.TW'), sleep=lambda s: None, max_requests=2)
    assert 'financial:official:2330.TW' not in store
    assert result['written']['complete'] is False and result['state'] == 'limited'


def test_put_many_leased_requires_live_ownership():
    from app.db import acquire_lease, release_lease, put_many_leased, get
    owner = acquire_lease('test:mops:lease', 60)
    assert owner
    assert put_many_leased({'test:mops:doc': {'v': 1}}, 'test:mops:lease', owner)
    assert get('test:mops:doc') == {'v': 1}
    assert not put_many_leased({'test:mops:doc': {'v': 2}}, 'test:mops:lease', 'someone-else')
    release_lease('test:mops:lease', owner)
    assert not put_many_leased({'test:mops:doc': {'v': 3}}, 'test:mops:lease', owner)
    assert get('test:mops:doc') == {'v': 1}



def test_put_many_leased_rejects_writer_that_waited_past_expiry_on_sqlite():
    import sqlite3
    import threading
    from app.db import engine, acquire_lease, put_many_leased, get
    if engine.dialect.name != 'sqlite':
        pytest.skip('SQLite write-lock wait')
    owner = acquire_lease('test:mops:race', 1)
    locked = threading.Event()

    def hold():
        conn = sqlite3.connect(engine.url.database)
        conn.execute('BEGIN IMMEDIATE')
        locked.set()
        time.sleep(1.6)
        conn.commit()
        conn.close()
    holder = threading.Thread(target=hold)
    holder.start()
    locked.wait(5)
    assert not put_many_leased({'test:mops:race-doc': {'v': 1}}, 'test:mops:race', owner, seconds=1)
    holder.join()
    assert get('test:mops:race-doc') is None



def test_tw_financials_stops_when_its_lease_commit_is_refused(monkeypatch):
    """The per-stock MOPSFIN writer also commits only under its live lease."""
    from unittest.mock import Mock
    import jobs.refresh_tw_financials as tw
    from tests.test_tw_financial_diagnostics import seed_metadata, payload
    from app.db import get
    seed_metadata()
    monkeypatch.setattr(tw, 'request', Mock(side_effect=[payload(), payload('roe_pct')]))
    monkeypatch.setattr(tw, 'put_many_leased', lambda docs, key, owner: False)
    from app.db import put
    put('jobs:tw_financials', {'state': 'active'})
    cursors = {k: get(k) for k in ('mopsfin:cursor', 'mopsfin:cursor:6488.TWO', 'mopsfin:feed:6488.TWO:eps')}
    result = tw.run(['6488.TWO'], max_requests=2)
    assert result['stop_reason'] == 'lease_lost' and result['updated_symbols'] == 0
    assert get('financial:official:6488.TWO') is None
    assert get('jobs:tw_financials') == {'state': 'active'}          # no job status written
    assert get('mopsfin:feed:6488.TWO:eps') == cursors['mopsfin:feed:6488.TWO:eps']
    assert get('mopsfin:cursor:6488.TWO') in (None, {'value': 0})    # progress not advanced


OLD_DIV_HEAD = DIV_HEAD.replace("<th colspan='3'>", "<th colspan='2'>").replace(
    "<th>法定盈餘公積發放之現金(元/股)</th><th>資本公積發放之現金(元/股)</th>",
    "<th>法定盈餘公積、資本公積發放之現金(元/股)</th>")


def old_div_row(code, progress, period, a, b='0.0', agm=None):
    return div_row(code, progress, period, a, b, agm=agm).replace(f"<td>{b}</td><td>0.0</td><td></td></tr>",
                                                                   f"<td>{b}</td><td></td></tr>")


def test_dividends_before_2020_combine_reserve_and_capital_cash_in_one_column():
    # Fiscal years up to 2019 (ROC 108) show one combined reserve/capital-surplus column.
    rows = (old_div_row('2412 - 中華電', '股東會確認', '108/01/01~108/12/31', '4.226', agm='109/05/29'),
            old_div_row('2884 - 玉山金', '股東會確認', '108/01/01~108/12/31', '0.71', '0.1', agm='109/06/12'))
    html = ("<html><body><center>股利分派情形彙總表 股利所屬年度:108</center><table>" + OLD_DIV_HEAD
            + ''.join(rows) + "</table></body></html>")
    parsed = mb.parse_dividends(html, 'sii', 2019)
    years = mb.fiscal_year_dividends(parsed, 2019)
    assert years['2412']['cash_per_share'] == 4.226
    assert years['2884']['cash_per_share'] == 0.81
    with pytest.raises(mb.ContractError):
        mb.parse_dividends(html.replace('法定盈餘公積、資本公積發放之現金', '其他現金'), 'sii', 2019)


def test_dividend_table_with_both_cash_layouts_is_refused():
    head = DIV_HEAD.replace("<th colspan='3'>", "<th colspan='4'>").replace(
        "<th>資本公積發放之現金(元/股)</th>", "<th>資本公積發放之現金(元/股)</th><th>法定盈餘公積、資本公積發放之現金(元/股)</th>")
    row = div_row('2412 - 中華電', '股東會確認', '108/01/01~108/12/31', '4.226', agm='109/05/29').replace(
        "<td></td></tr>", "<td>0.25</td><td></td></tr>")
    html = "<html><body><center>股利分派情形彙總表 股利所屬年度:108</center><table>" + head + row + "</table></body></html>"
    with pytest.raises(mb.ContractError, match='ambiguous'):
        mb.parse_dividends(html, 'sii', 2019)


def test_combined_cash_column_with_any_split_column_is_refused():
    head = OLD_DIV_HEAD.replace("<th colspan='2'>", "<th colspan='3'>").replace(
        "<th>法定盈餘公積、資本公積發放之現金(元/股)</th>",
        "<th>法定盈餘公積、資本公積發放之現金(元/股)</th><th>資本公積發放之現金(元/股)</th>")
    row = old_div_row('2412 - 中華電', '股東會確認', '108/01/01~108/12/31', '4.226', '0.10', agm='109/05/29').replace(
        "<td></td></tr>", "<td>0.25</td><td></td></tr>")
    html = "<html><body><center>股利分派情形彙總表 股利所屬年度:108</center><table>" + head + row + "</table></body></html>"
    with pytest.raises(mb.ContractError, match='ambiguous'):
        mb.parse_dividends(html, 'sii', 2019)


def _eps_snaps(income, ratios):
    s = lambda d: {'schema': job.SCHEMA, 'at': 1e9, 'as_of': '2026-12-31', 'data': d}
    out = {('t163sb04', 'otc', 2025): s({c: {'eps': e, 'revenue_thousand': 10.0} for c, e in income.items()})}
    if ratios is not None:
        out[('t51sb02', 'otc', 2025)] = s({c: {'eps': e, 'roe_pct': 5.0} for c, e in ratios.items()})
    return out


def test_disputed_eps_is_withheld_and_our_old_value_withdrawn():
    snaps = _eps_snaps({'7780': 0.51, '6488': 2.0, '6264': -0.5, '5000': 1.0},
                       {'7780': 5.06, '6488': 2.005, '6264': 0.5})       # 5000: no ratio row
    assert set(job.eps_disputes(snaps)[('otc', 2025)]) == {'7780', '6264'}
    updates, retract = job.collect(snaps, {'7780.TWO', '6488.TWO', '6264.TWO', '5000.TWO'})
    assert 'eps' not in updates['7780.TWO'][2025] and 'revenue' in updates['7780.TWO'][2025]
    assert updates['6488.TWO'][2025]['eps'][0] == 2.0 and updates['5000.TWO'][2025]['eps'][0] == 1.0
    keep = retract[('TWO', 2025, 'eps')]
    assert '7780' not in keep and '6488' in keep and '5000' in keep and '9999' in keep
    meta = job.source('t163sb04', 2025, 'TWD_PER_SHARE', 'b', '2026-12-01', market='otc')
    other = {'provenance': 'TPEx_eps', 'as_of': '2026-12-01'}
    store = FakeDB({
        'financial:official:7780.TWO': {'rows': {'2025': {'eps': 0.51, 'field_sources': {'eps': meta}}}},
        'financial:official:6264.TWO': {'rows': {'2025': {'eps': 0.5, 'field_sources': {'eps': other}}}},
        'financial:official:6488.TWO': {'rows': {'2025': {'eps': 2.0, 'field_sources': {'eps': meta}}}}})
    out = job.write(updates, retract, {'7780.TWO', '6488.TWO', '6264.TWO', '5000.TWO'}, store.db())
    assert out['retracted'] == 1
    assert 'eps' not in store['financial:official:7780.TWO']['rows']['2025']
    assert store['financial:official:6264.TWO']['rows']['2025']['eps'] == 0.5   # another source: untouched
    assert store['financial:official:6488.TWO']['rows']['2025']['eps'] == 2.0


def test_eps_returns_once_the_pages_agree_and_nothing_is_withdrawn_without_ratios():
    agreed = _eps_snaps({'7780': 5.06}, {'7780': 5.06})
    updates, retract = job.collect(agreed, {'7780.TWO'})
    assert updates['7780.TWO'][2025]['eps'][0] == 5.06 and '7780' in retract[('TWO', 2025, 'eps')]
    _, alone = job.collect(_eps_snaps({'7780': 0.51}, None), {'7780.TWO'})
    assert ('TWO', 2025, 'eps') not in alone
