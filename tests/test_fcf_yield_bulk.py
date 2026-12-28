"""MOPS XBRL free-cash-flow inputs, year-end closes and fiscal-year cash yields."""
import io
import zipfile
from datetime import date

import pytest

from app.providers import mops_xbrl as mx
from app.providers import year_end_close as yc
from app.services.multifactor import value_for
from app.services.v26_coverage_adapter import from_documents
from jobs import refresh_mops_bulk as job
from tests.test_mops_bulk import FakeDB, dividends, div_row, universe

OCF = 'ifrs-full:CashFlowsFromUsedInOperatingActivities'
PPE = 'ifrs-full:PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities'


def context(cid, code, start, end, segment=''):
    return (f'<xbrli:context id="{cid}"><xbrli:entity><xbrli:identifier scheme="http://www.twse.com.tw">'
            f'{code}</xbrli:identifier>{segment}</xbrli:entity><xbrli:period><xbrli:startDate>{start}'
            f'</xbrli:startDate><xbrli:endDate>{end}</xbrli:endDate></xbrli:period></xbrli:context>')


def fact(name, value, cid='From20250101To20251231', sign='-', unit='TWD', scale='3', fmt='ixt:numdotdecimal'):
    sign_attr = f' sign="{sign}"' if sign else ''
    return (f'<ix:nonFraction name="{name}" contextRef="{cid}" format="{fmt}" scale="{scale}"{sign_attr} '
            f'decimals="-3" unitRef="{unit}">{value}</ix:nonFraction>')


def report(code='2330', year=2025, facts=None, contexts=None):
    contexts = contexts if contexts is not None else [
        context(f'From{year}0101To{year}1231', code, f'{year}-01-01', f'{year}-12-31'),
        context(f'From{year - 1}0101To{year - 1}1231', code, f'{year - 1}-01-01', f'{year - 1}-12-31')]
    if facts is None:
        facts = [fact(OCF, '2,274,975,625', sign=None), fact(PPE, '1,272,410,529'),
                 fact(OCF, '1,826,177,068', cid=f'From{year - 1}0101To{year - 1}1231', sign=None)]
    return ('<html><body><ix:header><ix:resources>' + ''.join(contexts)
            + '<xbrli:unit id="TWD"><xbrli:measure>iso4217:TWD</xbrli:measure></xbrli:unit>'
            + '</ix:resources></ix:header>' + ''.join(facts) + '</body></html>')


def test_tsmc_2025_free_cash_flow_inputs():
    out = mx.parse_report(report(), 2025, '2330')
    assert out['ocf'] == 2_274_975_625_000
    assert out['capex'] == 1_272_410_529_000
    assert out['ocf'] - out['capex'] == 1_002_565_096_000


def test_negative_operating_cash_flow_and_zero_purchase():
    html = report(facts=[fact(OCF, '1,000'), fact(PPE, '-', sign=None)])
    out = mx.parse_report(html, 2025, '2330')
    assert out['ocf'] == -1_000_000 and out['capex'] == 0


def test_inflow_signed_purchase_is_rejected_not_flipped():
    out = mx.parse_report(report(facts=[fact(OCF, '1,000', sign=None), fact(PPE, '500', sign=None)]), 2025, '2330')
    assert 'capex' not in out and out['capex_rejected'] == 'inflow_signed_purchase'


def test_conflicting_duplicate_facts_are_rejected():
    html = report(facts=[fact(OCF, '1,000', sign=None), fact(OCF, '1,001', sign=None), fact(PPE, '5')])
    assert 'ocf' not in mx.parse_report(html, 2025, '2330')
    same = report(facts=[fact(OCF, '1,000', sign=None), fact(OCF, '1,000', sign=None), fact(PPE, '5')])
    assert mx.parse_report(same, 2025, '2330')['ocf'] == 1_000_000


def test_context_id_must_name_the_real_full_year_period_entity_and_no_dimension():
    wrong_period = [context('From20250101To20251231', '2330', '2025-07-01', '2025-12-31')]
    assert mx.parse_report(report(contexts=wrong_period), 2025, '2330') == {}
    other_entity = [context('From20250101To20251231', '2303', '2025-01-01', '2025-12-31')]
    assert mx.parse_report(report(contexts=other_entity), 2025, '2330') == {}
    segment = [context('From20250101To20251231', '2330', '2025-01-01', '2025-12-31',
                       segment='<xbrli:segment><xbrldi:explicitMember>x</xbrldi:explicitMember></xbrli:segment>')]
    assert mx.parse_report(report(contexts=segment), 2025, '2330') == {}


def test_non_twd_unit_and_unknown_format_are_ignored():
    usd = report(facts=[fact(OCF, '1,000', sign=None, unit='USD'), fact(PPE, '5', unit='USD')])
    assert mx.parse_report(usd, 2025, '2330') == {}
    odd = report(facts=[fact(OCF, '1.000', sign=None, fmt='ixt:numcommadecimal'), fact(PPE, '5')])
    assert 'ocf' not in mx.parse_report(odd, 2025, '2330')


def archive(tmp_path, members):
    path = tmp_path / 'x.zip'
    with zipfile.ZipFile(path, 'w') as z:
        for name, html in members.items():
            z.writestr(name, html)
    return str(path)


def test_archive_prefers_consolidated_and_never_falls_back(tmp_path):
    members = {
        'tifrs-fr1-m1-ci-cr-2330-2025Q4.html': report(),
        'tifrs-fr1-m1-ci-ir-2330-2025Q4.html': report(facts=[fact(OCF, '1', sign=None), fact(PPE, '1')]),
        # Consolidated report without a purchase fact: the individual one is not used instead.
        'tifrs-fr1-m1-ci-cr-1101-2025Q4.html': report('1101', facts=[fact(OCF, '9', sign=None)]),
        'tifrs-fr1-m1-ci-ir-1101-2025Q4.html': report('1101', facts=[fact(OCF, '9', sign=None), fact(PPE, '1')]),
        # Two consolidated reports for one company are ambiguous.
        'tifrs-fr1-m1-ci-cr-2303-2025Q4.html': report('2303'),
        'tifrs-fr1-m2-ci-cr-2303-2025Q4.html': report('2303'),
        'tifrs-fr1-m1-ci-cr-123456-2025Q4.html': report('123456'),     # six-digit: not a listed code
        'tifrs-fr1-m1-ci-cr-2454-2024Q4.html': report('2454', 2024),     # other year
    }
    pairs, stats = mx.parse_archive(archive(tmp_path, members), 2025)
    assert set(pairs) == {'2330'}
    assert pairs['2330']['scope'] == 'cr' and pairs['2330']['capex'] == 1_272_410_529_000
    assert stats['rejected'] == {'missing_capex': 1, 'duplicate_reports': 1}


def test_corrupt_archive_raises(tmp_path):
    path = tmp_path / 'bad.zip'
    path.write_bytes(b'PK\x03\x04broken')
    with pytest.raises(zipfile.BadZipFile):
        mx.parse_archive(str(path), 2025)


# ---- year-end closes

def tpex_payload(day, rows, total=None):
    roc = f'{day.year - 1911}/{day.month:02d}/{day.day:02d}'
    fields = ['代號', '名稱', '收盤', '漲跌']
    return {'date': day.strftime('%Y%m%d'), 'stat': 'ok', 'tables': [
        {'title': '上櫃股票行情', 'date': roc, 'totalCount': len(rows) if total is None else total,
         'fields': fields, 'data': [[c, 'X', p, '+0.1'] for c, p in rows]},
        {'title': '管理股票', 'date': None, 'totalCount': 0, 'fields': fields, 'data': []}]}


def test_tpex_holiday_is_no_session_and_trading_day_parses():
    assert yc.parse_tpex(tpex_payload(date(2024, 12, 28), []), date(2024, 12, 28)) is None
    closes = yc.parse_tpex(tpex_payload(date(2024, 12, 31), [('6488', '421.50'), ('006201', '22.55'),
                                                            ('1259', '---')]), date(2024, 12, 31))
    assert closes == {'6488': 421.5}
    with pytest.raises(ValueError):
        yc.parse_tpex(tpex_payload(date(2024, 12, 30), [('6488', '1')]), date(2024, 12, 31))


def test_twse_no_data_message_is_no_session():
    assert yc.parse_twse({'stat': '很抱歉，沒有符合條件的資料!'}, date(2023, 12, 30)) is None


def test_year_end_walks_back_only_over_non_trading_days():
    calls = []

    def fetch(market, day):
        calls.append(day)
        return None if day > date(2022, 12, 30) else {'2330': 448.5}
    out = yc.year_end('sii', 2022, fetch=fetch, sleep=lambda s: None)
    assert out == {'date': '2022-12-30', 'closes': {'2330': 448.5}}
    assert calls == [date(2022, 12, 30)]   # 31 Dec 2022 is a Saturday: not requested

    def broken(market, day):
        raise ValueError('format changed')
    with pytest.raises(ValueError):
        yc.year_end('sii', 2024, fetch=broken, sleep=lambda s: None)


# ---- job: collect, merge, retract

def snap(data, as_of='2026-12-13'):
    return {'schema': job.SCHEMA, 'at': 1e9, 'as_of': as_of, 'data': data}


def tifrs_data(pairs):
    return {'pairs': {c: {'ocf': o, 'capex': k, 'context': 'From20250101To20251231',
                          'filing': f'tifrs-fr1-m1-ci-cr-{c}-2025Q4.html', 'scope': 'cr', 'industry': 'ci'}
                      for c, (o, k) in pairs.items()}, 'stats': {}}


def test_collect_maps_archive_codes_to_their_single_market():
    snapshots = {('tifrs', 'all', 2025): snap(tifrs_data({'2330': (10, 4), '6488': (5, 1), '7777': (1, 1)}))}
    updates, retract = job.collect(snapshots, universe('2330.TW', '6488.TWO'))
    assert set(updates) == {'2330.TW', '6488.TWO'}
    assert retract[('TW', 2025, 'operating_cash_flow')] == {'2330'}


def test_yield_from_resolved_dividend_and_year_end_close():
    dividend = snap(job.snapshot_data('t05st09sub', 'sii', 2024, dividends(
        div_row('2330 - 台積電', '股東會確認', '113/01/01~113/12/31', '18.0'))))
    close = snap({'date': '2024-12-31', 'closes': {'2330': 1075.0}})
    updates, retract = job.collect({('t05st09sub', 'sii', 2024): dividend, ('close', 'sii', 2024): close},
                                   universe('2330.TW'))
    value, meta = updates['2330.TW'][2024]['cash_yield_pct']
    assert value == pytest.approx(18.0 / 1075 * 100)
    assert meta['price_date'] == '2024-12-31' and meta['price_source'] == 'TWSE_MI_INDEX'
    assert meta['yield_basis'] == job.YIELD_BASIS and meta['unit'] == 'PERCENT_POINTS'
    assert '2330' in retract[('TW', 2024, 'cash_yield_pct')]
    # Without a verified close snapshot nothing about yields may be withdrawn.
    _, no_close = job.collect({('t05st09sub', 'sii', 2024): dividend}, universe('2330.TW'))
    assert ('TW', 2024, 'cash_yield_pct') not in no_close


def pair_fields(ocf=10, capex=4, filing='f1'):
    meta = job.source('tifrs', 2025, 'TWD', 'b', '2026-12-13', url='u', filing=filing)
    return {'operating_cash_flow': (ocf, meta), 'capital_expenditure': (capex, meta)}


def counters():
    return {'filled': 0, 'revised': 0, 'retracted': 0, 'incomparable': 0, 'pair_conflicts': 0, 'mismatches': {}}


def test_pair_written_together_and_never_spliced_with_another_source():
    doc = {'rows': {}}
    c = counters()
    assert job.merge(doc, 2025, pair_fields(), [], c)
    assert doc['rows']['2025']['operating_cash_flow'] == 10 and c['filled'] == 2
    foreign = {'rows': {'2025': {'operating_cash_flow': 7, 'field_sources': {
        'operating_cash_flow': {'provenance': 'FinMind_cash_flow_annual'}}}}}
    c = counters()
    assert not job.merge(foreign, 2025, pair_fields(), [], c)
    assert 'capital_expenditure' not in foreign['rows']['2025']
    # Our half next to a foreign half: ours is withdrawn so no mixed FCF remains.
    mixed = {'rows': {'2025': {'operating_cash_flow': 7, 'capital_expenditure': 4, 'field_sources': {
        'operating_cash_flow': {'provenance': 'FinMind_cash_flow_annual'},
        'capital_expenditure': {'provenance': 'MOPS_bulk_tifrs', 'filing': 'f1'}}}}}
    c = counters()
    assert job.merge(mixed, 2025, pair_fields(), [], c)
    assert 'capital_expenditure' not in mixed['rows']['2025'] and c['pair_conflicts'] == 1


def test_own_pair_revised_together_and_unchanged_pair_not_rewritten():
    doc = {'rows': {}}
    job.merge(doc, 2025, pair_fields(), [], counters())
    assert not job.merge(doc, 2025, pair_fields(), [], counters())
    c = counters()
    assert job.merge(doc, 2025, pair_fields(11, 5, 'f2'), [], c)
    row = doc['rows']['2025']
    assert (row['operating_cash_flow'], row['capital_expenditure']) == (11, 5) and c['revised'] == 1
    assert row['field_sources']['capital_expenditure']['filing'] == 'f2'


def test_retraction_only_touches_this_jobs_own_field():
    doc = {'rows': {}}
    job.merge(doc, 2025, pair_fields(), [], counters())
    doc['rows']['2025']['cash_yield_pct'] = 3.0
    doc['rows']['2025']['field_sources']['cash_yield_pct'] = {'provenance': 'FinMind_x'}
    c = counters()
    assert job.merge(doc, 2025, {}, ['operating_cash_flow', 'capital_expenditure', 'cash_yield_pct'], c)
    row = doc['rows']['2025']
    assert 'operating_cash_flow' not in row and row['cash_yield_pct'] == 3.0 and c['retracted'] == 2


@pytest.mark.parametrize('broken_shadow,audited', [(False, False), (True, False), (False, True)])
def test_job_end_to_end_with_injected_sources_reaches_six_factor_coverage(monkeypatch, broken_shadow, audited):
    if broken_shadow:   # The dividend shadow check failing must not stop the FCF refresh.
        monkeypatch.setattr(job, 'audit_dividends', lambda *a: (_ for _ in ()).throw(RuntimeError('x')))
    store = FakeDB()
    if audited:   # mopsfin agrees on 30 companies: the year passes and is promoted in the same run.
        for c in range(1000, 1030):
            store[f'cashflow:official:{c}.TW'] = {'rows': {'2025': {'cash_dividends_paid': 5000, 'currency': 'TWD'}}}
    pairs = {f'{c}': (100 + c, 40) for c in range(1000, 1300)}

    def fetch_xbrl(year):
        return {'pairs': {c: {'ocf': o, 'capex': k, 'context': f'From{year}0101To{year}1231',
                              'filing': f'tifrs-fr1-m1-ci-cr-{c}-{year}Q4.html', 'scope': 'cr', 'industry': 'ci'}
                          for c, (o, k) in pairs.items()}, 'stats': {'pairs': len(pairs)},
                'dividends': {c: {'paid': 5000, 'signed': -5000, 'concept': 'DividendsPaidClassifiedAsFinancingActivities',
                                  'context': 'c', 'filing': f'tifrs-fr1-m1-ci-cr-{c}-{year}Q4.html',
                                  'industry': 'ci'} for c in pairs}}

    def fetch_close(market, day):
        if day.day != 31 and not (day.weekday() == 4 and day.day >= 29):
            return None   # walk back to the year's last Friday session
        return {f'{c}': 50.0 for c in range(1000, 1300)} if market == 'sii' else {f'{c}': 9.0 for c in range(5000, 5300)}

    def fetch(report, market, year):
        if report == 't05st09sub' and market == 'sii':
            rows = [div_row(f'{c} - X', '股東會確認', f'{year - 1911}/01/01~{year - 1911}/12/31', '2.0',
                            agm=f'{year - 1910}/05/21') for c in range(1000, 1300)]
            return dividends(*rows, year=year - 1911, filler=False)
        return ''
    allowed = {f'{c}.TW' for c in range(1000, 1300)} | {f'{c}.TWO' for c in range(5000, 5300)}
    result = job.run(db=store.db(), fetch=fetch, fetch_xbrl=fetch_xbrl, fetch_close=fetch_close,
                     today=date(2026, 12, 13), now=1e9, allowed=allowed, sleep=lambda s: None,
                     max_requests=500, seconds=100000)
    assert result['parsed']['tifrs|all|2025'] == 300
    # Dividends paid: own snapshot and an audit (no mopsfin values here), never a financial row.
    if broken_shadow:
        assert result['dividend_audit']['2025'] == {'status': 'error', 'error': 'RuntimeError'}
        assert 'mops_bulk:dividends:2025' not in store
        assert result['dividend_promotion'] == {'2025': 'held:no_audit'}
    elif audited:
        assert result['dividend_audit']['2025']['verdict'] == 'pass'
        assert result['dividend_promotion'] == {'2025': {'state': 'promoted', 'codes': 300, 'skipped': 0}}
    else:
        assert result['dividend_audit']['2025'] == {'status': 'stored', 'codes': 300, 'verdict': 'insufficient',
                                                    'compared': 0, 'agree': 0, 'by_concept': {}}
        assert len(store['mops_bulk:dividends:2025']['data']) == 300
        assert result['dividend_promotion'] == {'2025': 'held:insufficient'}
    assert 'dividends' not in store['mops_bulk:snap:tifrs:all:2025']['data']
    doc = store['financial:official:1000.TW']
    paid = {year: row.get('cash_dividends_paid') for year, row in doc['rows'].items() if 'cash_dividends_paid' in row}
    assert paid == ({'2025': 5000} if audited else {})
    if audited:
        assert store['cashflow:official:1000.TW'] == {'rows': {'2025': {'cash_dividends_paid': 5000, 'currency': 'TWD'}}}
    out = from_documents('1000.TW', {'financial:official:1000.TW': doc}, current_year=2026)
    assert out['factor_complete']['fcf'] and out['factor_complete']['cash_yield_pct']
    assert doc['rows']['2025']['cash_yield_pct'] == pytest.approx(4.0)


def test_close_source_blocked_cools_only_that_exchange():
    store = FakeDB()

    def fetch_close(market, day):
        if market == 'sii':
            raise yc.SourceBlocked('http_403')
        return None if day.day > 30 else {'6488': 400.0}
    result = job.run(db=store.db(), fetch=lambda *a: '', fetch_xbrl=lambda y: {'pairs': {}, 'stats': {}},
                     fetch_close=fetch_close, today=date(2026, 12, 13), now=1e9, allowed=universe('6488.TWO'),
                     sleep=lambda s: None, max_requests=500, seconds=100000)
    assert store[job.COOLDOWNS['twse']]['reason'] == 'http_403'
    assert job.COOLDOWNS['tpex'] not in store and job.COOLDOWN_KEY not in store
    assert any(label.startswith('close|otc|') for label in result['parsed']) or any(
        f['job'].startswith('close|otc|') for f in result['failures'])


def test_every_year_end_probe_counts_against_the_request_budget():
    store = FakeDB()
    seen = []

    def fetch_close(market, day):
        seen.append(day)
        return None
    result = job.run(db=store.db(), fetch=lambda *a: '', fetch_xbrl=lambda y: {'pairs': {}, 'stats': {}},
                     fetch_close=fetch_close, today=date(2026, 12, 13), now=1e9, allowed=universe('2330.TW'),
                     sleep=lambda s: None, max_requests=3, seconds=100000, reports={'close'})
    assert len(seen) == 3 and result['requests'] == 3 and result['stop_reason'] == 'request_budget'


# ---- grading

def test_yield_average_never_mixes_paid_and_fiscal_year_bases():
    paid = {'cash_yield_pct': 3.0, 'yield_basis': 'paid_calendar_year / unadjusted_year_end_close'}
    fiscal = {'cash_yield_pct': 6.0, 'field_sources': {'cash_yield_pct': {'yield_basis': job.YIELD_BASIS}}}
    rows = {'2025': fiscal, '2024': fiscal, '2023': paid, '2022': paid, '2021': paid}
    assert value_for({}, rows, 'yield_avg', 5, date(2026, 12, 13)) is None
    same = {str(y): fiscal for y in range(2021, 2026)}
    assert value_for({}, same, 'yield_avg', 5, date(2026, 12, 13)) == 6.0


def test_fcf_needs_both_inputs_from_one_mops_filing():
    def row(filing_capex):
        return {'operating_cash_flow': 10, 'capital_expenditure': 4, 'field_sources': {
            'operating_cash_flow': {'provenance': 'MOPS_bulk_tifrs', 'filing': 'a'},
            'capital_expenditure': {'provenance': 'MOPS_bulk_tifrs', 'filing': filing_capex}}}
    good = {str(y): row('a') for y in range(2021, 2026)}
    assert value_for({}, good, 'fcf_positive', 5, date(2026, 12, 13)) == 1
    bad = {**good, '2023': row('b')}
    assert value_for({}, bad, 'fcf_positive', 5, date(2026, 12, 13)) is None


# ---- Codex closing review, round 1

def test_shrunken_close_page_is_rejected_and_keeps_last_good_snapshot():
    previous = {'date': '2024-12-31', 'closes': {f'{c}': 10.0 for c in range(1000, 2000)}}
    short = {'date': '2024-12-31', 'closes': {f'{c}': 10.0 for c in range(1000, 1300)}}
    allowed = {f'{c}.TW' for c in range(1000, 2000)}
    assert job.accept('close', 'sii', 2024, short, previous, None, allowed) == \
        'close page shrank against the previous snapshot'
    assert job.accept('close', 'sii', 2024, previous, previous, None, allowed) is None


def test_default_budget_can_start_the_xbrl_archive_and_time_starvation_skips_only_that_kind():
    store = FakeDB()
    fetched = []
    result = job.run(db=store.db(), fetch=lambda *a: '',
                     fetch_xbrl=lambda y: fetched.append(y) or {'pairs': {}, 'stats': {}},
                     fetch_close=lambda m, d: None, today=date(2026, 12, 13), now=1e9,
                     allowed=universe('2330.TW'), sleep=lambda s: None, reports={'tifrs'})
    assert fetched   # 1200 s default leaves room for download, parse and the write phase
    closes = []
    result = job.run(db=FakeDB().db(), fetch=lambda *a: '', fetch_xbrl=lambda y: {'pairs': {}, 'stats': {}},
                     fetch_close=lambda m, d: closes.append(d) or None, today=date(2026, 12, 13), now=1e9,
                     allowed=universe('2330.TW'), sleep=lambda s: None, seconds=600,
                     reports={'tifrs', 'close'}, max_requests=3)
    assert closes and result['stop_reason'] == 'request_budget'   # closes still ran after tifrs was starved


def test_private_unlabelled_yield_does_not_inherit_the_replaced_basis():
    from app.services.multifactor import annual_rows
    fiscal = {'cash_yield_pct': 5.0, 'field_sources': {'cash_yield_pct': {'yield_basis': job.YIELD_BASIS}}}
    shared = {str(y): dict(fiscal) for y in range(2021, 2025)}
    shared['2025'] = {'cash_yield_pct': 3.0, 'yield_basis': 'paid_calendar_year / unadjusted_year_end_close'}
    docs = {'annual:shared:2330.TW': {'rows': shared},
            'annual:u:2330.TW': {'2025': {'cash_yield_pct': 4.0, 'source_url': 'https://x', 'as_of': '2026-01-01'}}}
    rows = annual_rows('u', '2330.TW', docs)
    assert value_for({}, rows, 'yield_avg', 5, date(2026, 12, 13)) == pytest.approx(4.8)


def test_mops_pair_without_filing_ids_is_not_accepted():
    row = {'operating_cash_flow': 10, 'capital_expenditure': 4, 'field_sources': {
        f: {'provenance': 'MOPS_bulk_tifrs'} for f in ('operating_cash_flow', 'capital_expenditure')}}
    rows = {str(y): row for y in range(2021, 2026)}
    assert value_for({}, rows, 'fcf_positive', 5, date(2026, 12, 13)) is None
    for f in row['field_sources'].values():
        f.update(url='https://x', unit='TWD', period_end='2025-12-31')
    out = from_documents('2330.TW', {'financial:official:2330.TW': {'rows': {'2025': row}}}, current_year=2026)
    assert 2025 in out['missing_years']['fcf']


def test_archive_counts_dividend_concepts_for_the_dry_run(tmp_path):
    """Diagnostic for moving cash_dividends_paid to the bulk archive: which concept names carry
    dividends in the full-year TWD context. Names and counts only; no values are kept."""
    paid = 'ifrs-full:DividendsPaidClassifiedAsFinancingActivities'
    members = {
        'tifrs-fr1-m1-ci-cr-2330-2025Q4.html': report(facts=[fact(OCF, '1', sign=None), fact(PPE, '1'),
                                                              fact(paid, '5')]),
        'tifrs-fr1-m1-ci-cr-1101-2025Q4.html': report('1101', facts=[fact(OCF, '9', sign=None), fact(PPE, '1'),
                                                                      fact(paid, '2'), fact(paid + 'X', '2', unit='USD')]),
    }
    pairs, stats = mx.parse_archive(archive(tmp_path, members), 2025)
    assert set(pairs) == {'2330', '1101'}
    assert stats['dividend_concepts'] == {paid: 2}
    assert 'dividend_concepts' not in pairs['2330']


DIV_FIN = 'ifrs-full:DividendsPaidClassifiedAsFinancingActivities'
DIV_OPS = 'ifrs-full:DividendsPaidClassifiedAsOperatingActivities'


@pytest.mark.parametrize('facts,expected', [
    ([fact(DIV_FIN, '5')], {'dividends_paid': 5000, 'dividends_concept': 'DividendsPaidClassifiedAsFinancingActivities'}),
    ([fact(DIV_OPS, '5')], {'dividends_paid': 5000, 'dividends_concept': 'DividendsPaidClassifiedAsOperatingActivities'}),
    ([fact(DIV_FIN, '5'), fact(DIV_OPS, '5')], {'dividends_paid': 5000}),            # Same amount twice.
    ([fact(DIV_FIN, '0', sign=None)], {'dividends_paid': 0}),                         # Explicit zero kept.
    ([fact(DIV_FIN, '5', sign=None)], {'dividends_rejected': 'inflow_signed_dividends'}),
    ([fact(DIV_FIN, '5'), fact(DIV_OPS, '7')], {'dividends_rejected': 'both_concepts'}),
    ([fact(DIV_FIN, '5'), fact(DIV_FIN, '6')], {'dividends_rejected': 'unreadable_or_conflicting'}),
    ([fact(DIV_FIN, '5', unit='USD')], {}),
])
def test_dividends_paid_extraction(facts, expected):
    out = mx.parse_report(report(facts=facts), 2025, '2330')
    assert {k: out[k] for k in expected if k in out} == expected
    if not expected:
        assert 'dividends_paid' not in out and 'dividends_rejected' not in out


def test_archive_dividends_are_independent_of_fcf_and_consolidated_only(tmp_path):
    members = {
        'tifrs-fr1-m1-ci-cr-2330-2025Q4.html': report(facts=[fact(DIV_FIN, '5')]),            # No FCF pair.
        'tifrs-fr1-m1-ci-ir-1101-2025Q4.html': report('1101', facts=[fact(OCF, '9', sign=None), fact(PPE, '1'),
                                                                      fact(DIV_FIN, '2')]),
        'tifrs-fr1-m1-ci-cr-2303-2025Q4.html': report('2303', facts=[fact(DIV_FIN, '2', sign=None)]),
    }
    pairs, stats, dividends = mx.parse_archive(archive(tmp_path, members), 2025, with_dividends=True)
    assert set(pairs) == {'1101'} and set(dividends) == {'2330'}
    assert dividends['2330']['paid'] == 5000 and dividends['2330']['signed'] == -5000
    assert stats['dividends'] == 1 and stats['dividends_individual_skipped'] == 1
    assert stats['dividends_rejected'] == {'inflow_signed_dividends': 1}
    assert len(mx.parse_archive(archive(tmp_path, members), 2025)) == 2   # Old callers unchanged.
