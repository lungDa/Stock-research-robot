from datetime import datetime, timezone

from app.agents.research_evidence import annual_evidence


def test_accepted_yield_keeps_its_own_basis():
    now = datetime(2026, 12, 14, tzinfo=timezone.utc)
    meta = {'provenance': 'MOPS_bulk_yield', 'unit': 'PERCENT_POINTS',
            'url': 'https://mopsov.twse.com.tw/server-java/t05st09sub', 'period_end': '2025-12-31',
            'price_date': '2025-12-31', 'price_source': 'TWSE_MI_INDEX',
            'dividend_basis': 'resolved_cash_dividend_for_fiscal_year',
            'yield_basis': 'resolved_fiscal_year_dividend / unadjusted_year_end_close',
            'published_at': '2026-06-01T00:00:00+08:00'}
    docs = {'financial:official:2330.TW': {'at': now.timestamp() - 86400, 'rows': {'2025': {
                'cash_yield_pct': 6.0, 'field_sources': {'cash_yield_pct': meta}}}},
            # Later prefixes hold other rows without any yield.
            'cashflow:official:2330.TW': {'at': now.timestamp(), 'rows': {'2025': {'cash_dividends_paid': 1}}}}
    rows = {'2025': {'cash_yield_pct': 6.0}}
    clean, evidence = annual_evidence('2330.TW', rows, docs, now)
    assert clean['2025']['cash_yield_pct'] == 6.0
    assert clean['2025']['yield_basis'] == meta['yield_basis']
