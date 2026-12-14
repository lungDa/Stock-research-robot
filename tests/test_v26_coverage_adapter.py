from app.services.v26_coverage_adapter import from_documents


def test_empty_neon_documents_do_not_claim_completeness():
    row = from_documents('2330.TW', {}, current_year=2026)
    assert row['complete_items'] == 0
    assert row['expected_items'] == 31
    assert row['verified'] is False
    assert row['missing_years']['cash_dividend_years'][0] == 2016


def test_existing_value_without_period_metadata_not_verified():
    docs = {'financial:official:2330.TW': {
        'rows': {'2025': {'eps': 12.5, 'source_url': 'https://example.org',
                          'unit': 'TWD_PER_SHARE'}}}}
    row = from_documents('2330.TW', docs, current_year=2026)
    assert row['complete_items'] == 0


def test_verified_period_metadata_counts_without_claiming_full_audit():
    docs = {'financial:official:2330.TW': {
        'rows': {'2025': {'eps': 12.5, 'source_url': 'https://example.org',
                          'unit': 'TWD_PER_SHARE', 'period_end': '2025-12-31'}}}}
    row = from_documents('2330.TW', docs, current_year=2026)
    assert row['complete_items'] == 1
    assert row['verified'] is False
    assert row['missing_years']['eps'] == [2021, 2022, 2023, 2024]


def test_reject_non_stock_symbol():
    import pytest
    with pytest.raises(ValueError):
        from_documents('0050.TW.EXTRA', {}, current_year=2026)

def test_fcf_derived_only_with_matching_annual_source_proof():
    row = {'operating_cash_flow': 100, 'capital_expenditure': 30,
           'field_sources': {
               'operating_cash_flow': {'url': 'https://example.org/ocf',
                                       'unit': 'TWD', 'period_end': '2025-12-31'},
               'capital_expenditure': {'url': 'https://example.org/capex',
                                       'unit': 'TWD', 'period_end': '2025-12-31'}}}
    docs = {'annual:shared:2330.TW': {'rows': {'2025': row}}}
    result = from_documents('2330.TW', docs, current_year=2026)
    assert result['missing_years']['fcf'] == [2021, 2022, 2023, 2024]
    row['field_sources']['capital_expenditure']['period_end'] = '2024-12-31'
    result = from_documents('2330.TW', docs, current_year=2026)
    assert 2025 in result['missing_years']['fcf']


def test_invalid_primary_source_does_not_mask_valid_secondary():
    docs = {
        'financial:official:2330.TW': {'rows': {'2025': {
            'eps': 1, 'source_url': 'https://example.org/first',
            'unit': 'TWD_PER_SHARE'}}},
        'eps:official:2330.TW': {'rows': {'2025': {
            'eps': 1, 'source_url': 'https://example.org/second',
            'unit': 'TWD_PER_SHARE', 'period_end': '2025-12-31'}}}}
    result = from_documents('2330.TW', docs, current_year=2026)
    assert result['complete_items'] == 1


def test_unproven_years_split_value_without_proof_from_no_value():
    # FinMind-style yield: a number with no price date / source / unit.
    docs = {'annual:shared:2330.TW': {'rows': {
        '2025': {'cash_yield_pct': 5.0, 'yield_basis': 'paid_calendar_year'},
        '2024': {'cash_yield_pct': 0},
        '2023': {'cash_yield_pct': None},
        '2022': {'cash_yield_pct': float('nan')},
        '2021': {'operating_cash_flow': 100, 'capital_expenditure': -30}}}}
    row = from_documents('2330.TW', docs, current_year=2026)
    assert row['missing_years']['cash_yield_pct'] == [2021, 2022, 2023, 2024, 2025]
    assert row['unproven_years']['cash_yield_pct'] == [2024, 2025]
    assert row['unproven_years']['fcf'] == [2021]
    assert row['complete_items'] == 0
    for field, years in row['unproven_years'].items():
        assert set(years) <= set(row['missing_years'][field])


def test_proven_year_is_not_reported_unproven():
    docs = {
        'annual:shared:2330.TW': {'rows': {'2025': {'eps': 1.0}}},
        'eps:official:2330.TW': {'rows': {'2025': {
            'eps': 1, 'source_url': 'https://example.org/second',
            'unit': 'TWD_PER_SHARE', 'period_end': '2025-12-31'}}}}
    row = from_documents('2330.TW', docs, current_year=2026)
    assert 2025 not in row['missing_years']['eps']
    assert 2025 not in row['unproven_years']['eps']


def test_unproven_years_cover_fcf_dividend_and_cagr_inputs():
    docs = {'annual:shared:2330.TW': {'rows': {
        '2025': {'fcf': 10, 'cash_dividend_years': 3, 'revenue_cagr': 4.2},
        '2024': {'operating_cash_flow': 100, 'cash_dividends_paid': 0},
        '2023': {'cash_dividend_per_share': 2.5},
        '2022': {'capital_expenditure': -5}}}}
    row = from_documents('2330.TW', docs, current_year=2026)
    unproven = row['unproven_years']
    assert unproven['fcf'] == [2025]
    assert unproven['cash_dividend_years'][-3:] == [2023, 2024, 2025]
    assert unproven['revenue_cagr'] == [2025]
    assert row['complete_items'] == 0
