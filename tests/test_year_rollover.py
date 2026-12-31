"""The turn of the year: last year's report is not due yet, so it is not 'missing data'."""
import copy
from datetime import date

import pytest

from app.services import multifactor as m
from app.services.market_recommendations import rank
from app.services.multifactor import MOPS_YIELD_BASIS, PAID_YIELD_BASIS

SOURCES = {'cash_yield_pct': {'yield_basis': MOPS_YIELD_BASIS},
           'cash_dividend_per_share': {'basis': m.FY_DIVIDEND}}


def year_row(year, **changes):
    return {'eps': 5.0, 'roe_pct': 20.0, 'cash_yield_pct': 6.0, 'cash_dividend_per_share': 3.0,
            'operating_cash_flow': 300.0, 'capital_expenditure': 50.0, 'cash_dividends_paid': 100.0,
            'revenue': 1000 * 1.1 ** (year - 2014), 'currency': 'TWD',
            'field_sources': copy.deepcopy(SOURCES), **changes}


def history(last=2025):
    return {str(y): year_row(y) for y in range(2014, last + 1)}


def quote(day, symbol='2330.TW'):
    return {'symbol': symbol, 'name': symbol, 'kind': 'STOCK', 'date': str(day), 'price': 110,
            'adjustment_status': 'verified', 'adjusted_close': 110, 'ma20': 100, 'ma60': 90}


@pytest.fixture(autouse=True)
def usable(monkeypatch):
    monkeypatch.setattr('app.services.freshness.market_usable', lambda *a: True)


def rate(rows, day):
    return m.evaluate(quote(day), m.DEFAULT, rows, today=day)


def years(rating):
    return {c['metric']: c['through_year'] for c in rating['checks'] if 'through_year' in c}


@pytest.mark.parametrize('day', [date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 4), date(2027, 3, 31), date(2027, 4, 30)])
def test_grade_is_continuous_until_the_report_is_due(day):
    rating = rate(history(), day)
    assert (rating['grade'], rating['score'], rating['coverage']) == ('強力買', 100.0, 100.0)
    assert set(years(rating).values()) == {2025}


def test_every_rule_keeps_its_exact_value_over_new_year():
    rows = history()
    before, after = rate(rows, date(2026, 12, 31)), rate(rows, date(2027, 1, 4))
    assert [c['value'] for c in before['checks']] == [c['value'] for c in after['checks']]


def test_a_published_report_counts_the_same_day_even_when_bad():
    rows = history()
    rows['2026'] = {'eps': -1.0, 'roe_pct': -3.0, 'revenue': 900.0, 'currency': 'TWD'}   # Cash flow not in yet.
    rating = rate(rows, date(2027, 2, 20))
    checks = {c['metric']: c for c in rating['checks']}
    assert checks['eps_latest']['through_year'] == 2026 and checks['eps_latest']['passed'] is False
    assert checks['eps_avg']['value'] == pytest.approx((5 * 4 - 1) / 5)
    assert checks['fcf_positive']['through_year'] == 2025
    assert rating['grade'] == '觀望'


def test_overdue_report_blocks_again():
    rating = rate(history(), date(2027, 5, 1))
    checks = {c['metric']: c for c in rating['checks']}
    assert rating['grade'] == '資料不足'
    assert checks['eps_latest']['passed'] is None and checks['eps_latest']['through_year'] == 2026
    assert checks['yield_avg']['through_year'] == 2025          # Dividends resolve by the AGM.
    assert m.latest_annual_year(history(), 'yield_avg', 5, date(2027, 8, 1)) == 2026


def test_a_hole_inside_the_window_is_still_missing():
    rows = history()
    del rows['2023']['eps']
    checks = {c['metric']: c for c in rate(rows, date(2027, 1, 4))['checks']}
    assert checks['eps_avg']['passed'] is None and checks['eps_latest']['passed'] is True


def test_two_years_behind_is_missing_not_shifted_twice():
    checks = {c['metric']: c for c in rate(history(2024), date(2027, 1, 4))['checks']}
    assert checks['eps_latest']['passed'] is None and checks['eps_latest']['through_year'] == 2025


def test_january_paid_yield_does_not_change_the_yield_definition():
    rows = history()
    rows['2026'] = {'cash_yield_pct': 1.0, 'yield_basis': PAID_YIELD_BASIS, 'currency': 'TWD'}
    assert m.yield_window(rows, 5, date(2027, 1, 4)) == (6.0, MOPS_YIELD_BASIS)
    for row in rows.values():          # A series on the paid basis all along does move on.
        row.pop('field_sources', None)
        row['yield_basis'] = PAID_YIELD_BASIS
    assert m.yield_window(rows, 5, date(2027, 1, 4)) == (5.0, PAID_YIELD_BASIS)


def test_top10_is_not_emptied_and_companies_may_publish_at_different_times():
    early = history(2026)
    items = [(quote(date(2027, 1, 4), '1101.TW'), history()), (quote(date(2027, 1, 4), '2330.TW'), early)]
    report = rank(items, m.DEFAULT, date(2027, 1, 4))
    assert (report['round'], report['eligible'], report['matched']) == (0, 2, 2)
    assert [years(d['rating'])['eps_latest'] for d in report['items']] == [2025, 2026]


def test_data_status_names_the_year_that_is_really_missing(monkeypatch):
    from app.services import data_quality
    day = date(2027, 1, 4)
    monkeypatch.setattr(data_quality, 'local_now', lambda: __import__('datetime').datetime(2027, 1, 4, 12))
    rows = history()
    del rows['2025']['eps']
    report = data_quality.report(quote(day), rows, rate(rows, day), lambda k, d=None: d)
    fields = {f['metric']: f for f in report['rule_fields']}
    assert fields['eps_latest']['missing_years'] == [2025]
    assert fields['roe_avg']['missing_years'] == []


def judged(rows, metric, day, years=5):
    return m.latest_annual_year(rows, metric, years, day), m.value_for({}, rows, metric, years, day)


def test_losing_one_published_figure_never_improves_the_grade():
    day = date(2027, 3, 1)
    for field in ('eps', 'roe_pct', 'revenue', 'operating_cash_flow', 'capital_expenditure', 'cash_dividends_paid'):
        rows = history(2026)
        del rows['2026'][field]
        assert rate(rows, day)['grade'] == '資料不足', field


def test_new_cash_flow_without_dividends_paid_blocks_coverage():
    rows = history(2026)
    del rows['2026']['cash_dividends_paid']
    assert judged(rows, 'fcf_coverage', date(2027, 3, 1)) == (2026, None)


def test_resolved_zero_dividend_counts_at_once():
    rows = history()
    for row in rows.values():          # Older years only on the paid basis.
        row['field_sources'] = {}
        row['yield_basis'] = PAID_YIELD_BASIS
    rows['2026'] = {'cash_yield_pct': 0.0, 'cash_dividend_per_share': 0.0, 'currency': 'TWD',
                    'cash_dividends_paid': 100.0,          # Paid in 2026, for fiscal 2025.
                    'field_sources': copy.deepcopy(SOURCES)}
    day = date(2027, 3, 1)
    assert judged(rows, 'dividend_streak', day, 10) == (2026, 0)
    assert judged(rows, 'yield_avg', day) == (2026, None)      # Mixed definitions: never 6%.
    assert judged(rows, 'yield_avg', day, 1) == (2026, 0.0)


def test_cash_paid_in_january_does_not_count_one_dividend_twice():
    rows = {str(y): year_row(y, cash_dividends_paid=None) for y in range(2014, 2026)}
    rows['2016']['cash_dividend_per_share'] = 0.0
    before = judged(rows, 'dividend_streak', date(2026, 12, 31), 10)
    rows['2026'] = {'cash_dividend_per_share': 3.0, 'currency': 'TWD'}   # FinMind: paid in 2026.
    assert before == (2025, 9) == judged(rows, 'dividend_streak', date(2027, 1, 4), 10)


@pytest.mark.parametrize('metric,years,last_day', [('eps_avg', 5, date(2027, 4, 30)), ('fcf_coverage', 5, date(2027, 4, 30)),
                                                   ('yield_avg', 5, date(2027, 7, 31))])
def test_deadline_edges(metric, years, last_day):
    from datetime import timedelta
    assert m.latest_annual_year(history(), metric, years, last_day) == 2025
    assert m.latest_annual_year(history(), metric, years, last_day + timedelta(days=1)) == 2026


def test_defensive_screen_and_four_modes_use_the_same_year(monkeypatch):
    from app.day_trader.reporting import _component
    from jobs import rank_defensive_market as d
    import pandas as pd
    day = date(2027, 1, 4)
    monkeypatch.setattr(d, 'annual_rows', lambda user, symbol, docs: history())
    closes = pd.bdate_range(end=str(day), periods=60)
    bars = {'rows': [{'date': str(x.date()), 'close': 100 + i} for i, x in enumerate(closes)]}
    assert d.screen_candidate('2330.TW', bars, closes, day, {}) == 'passed'
    annual = [c for c in rate(history(), day)['checks'] if c['metric'] in m.ANNUAL]
    assert _component(annual) == 100          # Long-term and combined modes keep a fundamental score.


def test_resolved_zero_inside_the_window_still_ends_the_streak_after_new_year():
    rows = history()
    rows['2025']['cash_dividend_per_share'] = 0.0      # 100 was still paid in 2025, for fiscal 2024.
    assert judged(rows, 'dividend_streak', date(2026, 12, 31), 10) == (2025, 0)
    rows['2026'] = {'cash_dividend_per_share': 3.0, 'currency': 'TWD'}
    assert judged(rows, 'dividend_streak', date(2027, 1, 4), 10) == (2025, 0)
    assert judged(rows, 'dividend_streak', date(2027, 8, 1), 10) == (2026, 1)


def test_resolved_dividend_counts_as_published_with_or_without_the_paid_total():
    rows = history(2026)
    assert m.latest_annual_year(rows, 'dividend_streak', 10, date(2027, 3, 1)) == 2026
    del rows['2026']['cash_dividends_paid']
    assert m.latest_annual_year(rows, 'dividend_streak', 10, date(2027, 3, 1)) == 2026


def test_zero_paid_yield_waits_for_the_resolution_too():
    rows = history()
    rows['2026'] = {'cash_yield_pct': 0.0, 'yield_basis': PAID_YIELD_BASIS, 'currency': 'TWD'}
    assert m.yield_window(rows, 5, date(2027, 1, 4)) == (6.0, MOPS_YIELD_BASIS)


def test_official_zero_beside_a_paid_amount_survives_the_merge():
    paid = {'cash_dividend_per_share': 3.0, 'cash_yield_pct': 6.0, 'yield_basis': PAID_YIELD_BASIS, 'currency': 'TWD'}
    meta = {'cash_dividend_per_share': {'basis': m.FY_DIVIDEND, 'as_of': '2027-02-25'}}
    docs = {'annual:shared:2330.TW': {'rows': {str(y): dict(paid) for y in range(2017, 2027)}},
            'financial:official:2330.TW': {'rows': {'2026': {'cash_dividend_per_share': 0.0, 'currency': 'TWD',
                                                             'field_sources': meta}}}}
    rows = m.annual_rows('u', '2330.TW', docs)
    assert rows['2026']['cash_dividend_per_share'] == 3.0          # The paid amount keeps its place.
    assert judged(rows, 'dividend_streak', date(2027, 3, 1), 10) == (2026, 0)


def test_resolved_dividend_without_a_yield_is_missing_not_last_years_yield():
    rows = history()
    rows['2026'] = {'cash_dividend_per_share': 0.0, 'currency': 'TWD',
                    'field_sources': {'cash_dividend_per_share': {'basis': m.FY_DIVIDEND}}}
    assert judged(rows, 'yield_avg', date(2027, 3, 1)) == (2026, None)


def test_net_income_alone_already_means_the_year_is_reported():
    rows = history()
    rows['2026'] = {'net_income': -100.0, 'currency': 'TWD'}
    assert judged(rows, 'eps_latest', date(2027, 3, 1)) == (2026, None)
    assert rate(rows, date(2027, 3, 1))['grade'] == '資料不足'


def test_paid_only_history_moves_on_with_the_paid_dividend():
    rows = history()
    for row in rows.values():
        row.update(field_sources={}, yield_basis=PAID_YIELD_BASIS)
    rows['2026'] = {'cash_dividend_per_share': 1.0, 'currency': 'TWD'}      # No year-end close yet.
    assert judged(rows, 'yield_avg', date(2027, 3, 1)) == (2026, None)


def test_personal_yield_counts_at_once():
    rows = history()
    rows['2026'] = {'cash_yield_pct': 1.0, 'currency': 'TWD'}
    assert judged(rows, 'yield_avg', date(2027, 1, 4)) == (2026, 5.0)


def test_one_fiscal_year_among_paid_ones_does_not_hold_back_a_paid_window():
    rows = history()
    for row in rows.values():
        row.update(field_sources={}, yield_basis=PAID_YIELD_BASIS)
    rows['2024'].update(field_sources=copy.deepcopy(SOURCES), **{m.PAID_YIELD: {'value': 6.0, 'yield_basis': PAID_YIELD_BASIS}})
    rows['2026'] = {'cash_dividend_per_share': 0.0, 'cash_yield_pct': 0.0, 'yield_basis': PAID_YIELD_BASIS, 'currency': 'TWD'}
    year, value = judged(rows, 'yield_avg', date(2027, 1, 4))
    assert year == 2026 and value == pytest.approx(4.8)


@pytest.mark.parametrize('row', [{'cash_dividends_paid': 0.0}, {'cash_dividends_paid': 0.0, 'cash_dividend_per_share': 0.0}])
def test_a_year_without_any_payment_is_used_at_once(row):
    for basis in (MOPS_YIELD_BASIS, PAID_YIELD_BASIS):
        rows = history()
        if basis == PAID_YIELD_BASIS:
            for year, old in rows.items():
                if year != '2024':
                    old.update(field_sources={}, yield_basis=PAID_YIELD_BASIS)
        rows['2026'] = {**row, 'currency': 'TWD'}
        assert judged(rows, 'dividend_streak', date(2027, 3, 1), 10) == (2026, 0)
        assert judged(rows, 'yield_avg', date(2027, 3, 1)) == (2026, None)
