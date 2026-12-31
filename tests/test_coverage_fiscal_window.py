"""Coverage windows follow the publication deadline, not the calendar year."""
from datetime import date, timedelta

from app.services.fiscal_year import publication_deadline
from jobs.v26_six_factor_coverage import field_ends


def test_previous_year_is_not_a_gap_until_its_deadline():
    jan = field_ends(date(2027, 1, 1))
    assert set(jan.values()) == {2025}
    fin = publication_deadline('financial', 2026)
    div = publication_deadline('dividend', 2026)
    assert fin < div
    # The deadline is the last day the year may still be missing.
    before, at = field_ends(fin), field_ends(fin + timedelta(days=1))
    assert before['eps'] == 2025 and at['eps'] == at['roe_pct'] == at['fcf'] == at['revenue_cagr'] == 2026
    assert at['cash_yield_pct'] == at['cash_dividend_years'] == 2025
    assert field_ends(div)['cash_yield_pct'] == 2025
    after = field_ends(div + timedelta(days=1))
    assert set(after.values()) == {2026}


def test_dec31_matches_the_old_fixed_window():
    assert set(field_ends(date(2026, 12, 31)).values()) == {2025}
    assert field_ends(None, 2027) == {f: 2026 for f in field_ends(date(2027, 7, 1))}


def test_rolling_observations_survive_new_year_when_window_unchanged():
    from app.services.rolling_coverage import accumulate
    row = {'six_known': 2, 'six_expected': 2, 'missing_by_factor': {}}
    ends = field_ends(date(2026, 12, 31))
    first = accumulate(None, ['1101.TW'], {'1101.TW': row}, 2026, 1000.0, True, window=ends)
    kept = accumulate(first, ['1101.TW'], {}, 2027, 2000.0, True, window=field_ends(date(2027, 1, 1)))
    assert '1101.TW' in kept['entries']
    # A document stored before windows existed (year only) is read as year-1 everywhere.
    legacy = {k: v for k, v in first.items() if k != 'window'}
    assert '1101.TW' in accumulate(legacy, ['1101.TW'], {}, 2027, 2000.0, True,
                                   window=field_ends(date(2027, 1, 1)))['entries']
    moved = accumulate(first, ['1101.TW'], {}, 2027, 2000.0, True,
                       window=field_ends(publication_deadline('financial', 2026) + timedelta(days=1)))
    assert moved['entries'] == {}
