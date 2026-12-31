"""Rating formulas against hand calculations and an independent exact re-implementation.

EPS and ROE are the annual figures MOPS prints in its 財務分析 summary (t51sb02, 上市, fiscal
2021 to 2025, read 2026-12-31). Expected results were worked out by hand, not by the code.
"""
import random
from datetime import date
from fractions import Fraction

import pytest

from app.services.multifactor import DEFAULT, annual_rows, evaluate, value_for

TODAY = date(2026, 12, 31)
YEARS = (2021, 2022, 2023, 2024, 2025)
REPORTED = {
    '2330.TW': ((23.01, 39.2, 32.34, 45.25, 66.26), (29.69, 39.76, 26.18, 30.29, 35.39)),
    '2002.TW': ((4.02, 1.15, .11, .13, -.29), (19.41, 4.84, 1.01, 1.13, -1.04)),
    '2603.TW': ((45.57, 87.07, 16.7, 64.87, 31.68), (114.69, 73.66, 7.59, 26.83, 11.82)),
}


@pytest.mark.parametrize('symbol, latest, eps_avg, roe_avg', [
    ('2330.TW', 66.26, 41.212, 32.262),   # 206.06 / 5, 161.31 / 5
    ('2002.TW', -.29, 1.024, 5.07),       # 5.12 / 5, 25.35 / 5: a loss year stays in the average
    ('2603.TW', 31.68, 49.178, 46.918),   # 245.89 / 5, 234.59 / 5
])
def test_reported_eps_and_roe_match_hand_averages(symbol, latest, eps_avg, roe_avg):
    eps, roe = REPORTED[symbol]
    docs = {'financial:official:' + symbol: {'rows': {
        str(y): {'eps': e, 'roe_pct': r, 'currency': 'TWD'} for y, e, r in zip(YEARS, eps, roe)}}}
    rows = annual_rows('u1', symbol, documents=docs)
    assert value_for({}, rows, 'eps_latest', 1, TODAY) == latest
    assert value_for({}, rows, 'eps_avg', 5, TODAY) == pytest.approx(eps_avg, abs=1e-9)
    assert value_for({}, rows, 'roe_avg', 5, TODAY) == pytest.approx(roe_avg, abs=1e-9)


def _rows(**series):
    """Newest year last; a six-value series starts one year earlier."""
    rows = {}
    for field, values in series.items():
        for year, value in zip(range(2026 - len(values), 2026), values):
            rows.setdefault(str(year), {})[field] = value
    return rows


def test_cash_flow_growth_and_dividend_formulas_by_hand():
    rows = _rows(operating_cash_flow=(10, 9, 8, 12, 20), capital_expenditure=(4, 3, 5, 4, 5),
                 cash_dividends_paid=(3, 4, 2, 5, 6))
    # FCF 6, 6, 3, 8, 15; coverage 2, 1.5, 1.5, 1.6, 2.5: the lowest year counts.
    assert value_for({}, rows, 'fcf_positive', 5, TODAY) == 1
    assert value_for({}, rows, 'fcf_coverage', 5, TODAY) == 1.5
    rows['2023']['capital_expenditure'] = 8   # FCF exactly 0 is not positive.
    assert value_for({}, rows, 'fcf_positive', 5, TODAY) == 0
    assert value_for({}, rows, 'fcf_coverage', 5, TODAY) == 0
    # 100 -> 161.051 in five years is 1.1 ** 5: ten percent a year, whatever happened between.
    assert value_for({}, _rows(revenue=(100, 300, 50, 80, 90, 161.051)), 'revenue_cagr', 5, TODAY) == pytest.approx(10)
    assert value_for({}, _rows(revenue=(0, 1, 1, 1, 1, 1)), 'revenue_cagr', 5, TODAY) is None
    # 3 / 50, 4 / 80, 2 / 40, 5 / 62.5, 6 / 75 = 6, 5, 5, 8, 8 percent; mean 6.4.
    assert value_for({}, _rows(cash_yield_pct=(6, 5, 5, 8, 8)), 'yield_avg', 5, TODAY) == pytest.approx(6.4)
    streak = _rows(cash_dividend_per_share=(1, 1, 0, 1, 1, 1, 1, 1, 1, 1))
    assert value_for({}, streak, 'dividend_streak', 10, TODAY) == 7


def test_rule_boundaries_follow_the_printed_operators():
    rows = _rows(eps=(1, 1, 1, 6, 1), roe_pct=(15,) * 5, cash_yield_pct=(5,) * 5,
                 operating_cash_flow=(3,) * 5, capital_expenditure=(1,) * 5, cash_dividends_paid=(2,) * 5,
                 revenue=(100,) * 5 + (127.62815625,), cash_dividend_per_share=(1,) * 10)
    data = {'kind': 'STOCK', 'symbol': '2330.TW'}
    config = {**DEFAULT, 'stock_rules': [r for r in DEFAULT['stock_rules'] if r['required']]}
    result = evaluate(data, config, rows, TODAY, market_check=lambda *a: True)
    passed = {check['metric']: check['passed'] for check in result['checks']}
    # Exactly on the line: ">" fails, ">=" and "==" pass. (EPS mean is 2, not above 2.)
    assert {k for k, ok in passed.items() if ok} == {'dividend_streak', 'fcf_positive', 'fcf_coverage'}
    assert result['score'] == 37.5 and result['grade'] == '觀望'   # 3 of 8 equal weights


def _exact(rows, metric, years):
    """Independent definition in exact fractions; None when any needed year is absent."""
    need = {'eps_latest': 1, 'revenue_cagr': years + 1}.get(metric, years)
    window = [rows.get(str(2025 - i), {}) for i in range(need)]

    def column(name):
        values = [row.get(name) for row in window]
        return None if None in values else [Fraction(v) for v in values]
    if metric in ('fcf_positive', 'fcf_coverage'):
        ocf, capex, paid = map(column, ('operating_cash_flow', 'capital_expenditure', 'cash_dividends_paid'))
        if ocf is None or capex is None:
            return None
        free = [a - b for a, b in zip(ocf, capex)]
        if metric == 'fcf_positive':
            return Fraction(int(min(free) > 0))
        if paid is None:
            return None
        return min(f / p if p else Fraction(int(f > 0)) for f, p in zip(free, paid))
    values = column({'eps_latest': 'eps', 'eps_avg': 'eps', 'roe_avg': 'roe_pct',
                     'yield_avg': 'cash_yield_pct', 'revenue_cagr': 'revenue'}[metric])
    if values is None:
        return None
    if metric == 'revenue_cagr':
        return values[0], values[-1]
    return values[0] if metric == 'eps_latest' else sum(values) / years


def test_random_windows_match_the_independent_definition():
    rng = random.Random(9)
    metrics = ('eps_latest', 'eps_avg', 'roe_avg', 'yield_avg', 'fcf_positive', 'fcf_coverage', 'revenue_cagr')
    computed = 0
    for _ in range(1500):
        rows = {str(year): {
            'eps': rng.randint(-500, 3000) / 100, 'roe_pct': rng.randint(-2000, 6000) / 100,
            'cash_yield_pct': rng.randint(0, 1200) / 100, 'revenue': rng.randint(1, 10**9),
            'operating_cash_flow': rng.randint(-10**6, 10**8), 'capital_expenditure': rng.randint(0, 10**7),
            'cash_dividends_paid': rng.choice([0, rng.randint(1, 10**7)])} for year in range(2020, 2026)}
        if rng.random() < .3:
            del rows[str(rng.randint(2020, 2025))][rng.choice(['eps', 'roe_pct', 'revenue', 'cash_yield_pct',
                                                              'operating_cash_flow', 'cash_dividends_paid'])]
        for metric in metrics:
            years = 1 if metric == 'eps_latest' else 5
            actual, expected = value_for({}, rows, metric, years, TODAY), _exact(rows, metric, years)
            assert (actual is None) == (expected is None), (metric, rows)
            if expected is None:
                continue
            computed += 1
            if metric == 'revenue_cagr':   # Invert it: growing the first year by the rate gives the last.
                last, first = expected
                assert float(first) * (1 + actual / 100) ** 5 == pytest.approx(float(last), rel=1e-9)
            else:
                assert actual == pytest.approx(float(expected), rel=1e-9, abs=1e-9)
    assert computed > 9000
