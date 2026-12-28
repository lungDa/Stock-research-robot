"""One check for a cash-dividends-paid value that jobs.refresh_mops_bulk promoted from the MOPS
XBRL archive into financial:official:* (precedence: personal > shared > mopsfin > this)."""
import math

PROVENANCE = 'MOPS_bulk_tifrs'
BASIS = 'reported_full_year_cash_dividend_outflow'
ROW_BASIS = 'reported full-year consolidated cash-flow outflow; TWD'


def verified_paid(row, year):
    """The value when ``row`` (financial:official rows[year]) holds a promoted, fully attributed
    full-year TWD outflow; None otherwise. An explicit zero is a value."""
    if not isinstance(row, dict) or row.get('currency') not in (None, 'TWD'):
        return None
    value = row.get('cash_dividends_paid')
    meta = (row.get('field_sources') or {}).get('cash_dividends_paid') or {}
    if (type(value) in (int, float) and math.isfinite(value) and value >= 0 and isinstance(meta, dict)
            and meta.get('provenance') == PROVENANCE and meta.get('basis') == BASIS
            and meta.get('unit') == 'TWD' and str(meta.get('url', '')).startswith('https://')
            and meta.get('period_start') == f'{year}-01-01' and meta.get('period_end') == f'{year}-12-31'
            and meta.get('statement_scope') == 'cr'):
        return value
    return None
