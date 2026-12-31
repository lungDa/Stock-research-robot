"""Conservative six-factor adapter over existing Neon document keys.

This is a per-stock diagnostic, not a verified all-market completeness audit.
Missing provenance or period metadata stays missing; no synthetic values.
"""
import re
import math
from datetime import date
from app.db import get_many
from jobs.v26_six_factor_coverage import inspect

PREFIXES = ('financial:official:', 'annual:shared:', 'eps:official:',
            'cashflow:official:')
FIELDS = ('eps', 'roe_pct', 'fcf', 'revenue_cagr',
          'cash_yield_pct', 'cash_dividend_years')
CODE = re.compile(r'^\d{4}\.(TW|TWO)$')
# Full-year revenue: four summed quarters, or the Q4 year-to-date report.
REVENUE_BASES = ('sum_four_reported_quarters', 'reported_Q4_year_to_date')


def _source(row, field):
    sources = row.get('field_sources') or {}
    meta = sources.get(field) if isinstance(sources, dict) else {}
    return meta if isinstance(meta, dict) else {}


def _derived_fcf(row, year):
    """Only derive annual FCF when OCF and capex have matching proven periods."""
    fields = ('operating_cash_flow', 'capital_expenditure')
    metas = [_source(row, f) for f in fields]
    for field, meta in zip(fields, metas):
        value = row.get(field)
        if type(value) not in (int, float) or not math.isfinite(value):
            return None
        if not meta.get('url') or not meta.get('unit'):
            return None
        if meta.get('period_end') != f'{year}-12-31':
            return None
    if metas[0]['unit'] != metas[1]['unit'] or row['capital_expenditure'] < 0:
        return None
    # A MOPS XBRL value is only paired with its own filing's counterpart.
    mops = [m.get('provenance') == 'MOPS_bulk_tifrs' for m in metas]
    if any(mops) and not (all(mops) and metas[0].get('filing') and metas[0].get('filing') == metas[1].get('filing')):
        return None
    return {'value': row['operating_cash_flow'] - row['capital_expenditure'],
            'year': year, 'source_url': metas[0]['url'],
            'unit': metas[0]['unit'], 'period_end': f'{year}-12-31',
            'cashflow_basis': 'annual_ocf_minus_positive_capex'}


def _record(row, field, year):
    if not isinstance(row, dict):
        return None
    if field == 'cash_dividend_years' and row.get(field) is None:
        # A verified paid common-dividend cash-flow total proves the annual
        # payment observation (including explicitly reported zero). It does
        # not prove a per-share amount or a positive dividend streak.
        meta=_source(row,'cash_dividends_paid')
        value=row.get('cash_dividends_paid')
        if (type(value) in (int,float) and math.isfinite(value) and value>=0
                and meta.get('unit')=='TWD' and str(meta.get('url','')).startswith('https://')
                and meta.get('period_start')==f'{year}-01-01' and meta.get('period_end')==f'{year}-12-31'
                and meta.get('basis') in ('reported_full_year_cash_dividend_outflow','reported_Q4_year_to_date_cash_dividend_outflow')):
            return {'value':value,'year':year,'source_url':meta['url'],'unit':'TWD','period_end':meta['period_end'],
                    'dividend_basis':meta['basis']}
        # A resolved (AGM-approved, or board-approved interim) cash dividend
        # per share whose periods tile the fiscal year also observes the year.
        meta=_source(row,'cash_dividend_per_share')
        value=row.get('cash_dividend_per_share')
        if (type(value) in (int,float) and math.isfinite(value) and value>=0
                and meta.get('unit')=='TWD_PER_SHARE' and str(meta.get('url','')).startswith('https://')
                and meta.get('period_start')==f'{year}-01-01' and meta.get('period_end')==f'{year}-12-31'
                and meta.get('basis')=='resolved_cash_dividend_for_fiscal_year'):
            return {'value':value,'year':year,'source_url':meta['url'],'unit':'TWD_PER_SHARE','period_end':meta['period_end'],
                    'dividend_basis':'resolved_cash_dividend_for_fiscal_year'}
        return None
    if field == 'fcf' and row.get('fcf') is None:
        return _derived_fcf(row, year)
    value = row.get(field)
    meta = _source(row, field)
    source_url = meta.get('url') or row.get('source_url')
    unit = meta.get('unit') or row.get('unit')
    if not source_url or not unit or type(value) not in (int, float) or not math.isfinite(value):
        return None
    record = {'value': value, 'year': year, 'source_url': source_url,
              'unit': unit, 'period_end': meta.get('period_end') or row.get('period_end')}
    if field == 'fcf':
        record['cashflow_basis'] = meta.get('cashflow_basis') or row.get('cashflow_basis')
    if field == 'cash_yield_pct':
        record.update(price_date=meta.get('price_date') or row.get('price_date'),
                      dividend_basis=meta.get('dividend_basis') or row.get('dividend_basis'),
                      price_source=meta.get('price_source') or row.get('price_source'))
    return record


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _numeric_present(row, field):
    """A stored number exists for this factor, whether or not it is proven.

    Zero counts as a value. For revenue CAGR only a directly stored figure
    counts; the six-year derivation is not classified here."""
    if not isinstance(row, dict):
        return False
    if field == 'fcf':
        return _finite(row.get('fcf')) or (_finite(row.get('operating_cash_flow'))
                                           and _finite(row.get('capital_expenditure')))
    if field == 'cash_dividend_years':
        return _finite(row.get('cash_dividend_years')) or _finite(row.get('cash_dividends_paid')) \
            or _finite(row.get('cash_dividend_per_share'))
    return _finite(row.get(field))


def from_documents(symbol, documents, current_year=None, today=None):
    if not CODE.fullmatch(symbol):
        raise ValueError('限四碼台灣上市上櫃股票')
    from jobs.v26_six_factor_coverage import field_ends
    factors = {field: {} for field in FIELDS}
    revenues={}
    present = {field: set() for field in FIELDS}
    for prefix in PREFIXES:
        rows = (documents.get(prefix + symbol) or {}).get('rows') or {}
        if not isinstance(rows, dict):
            continue
        for year_key, row in rows.items():
            if not str(year_key).isdigit():
                continue
            year = int(year_key)
            if isinstance(row,dict):
                meta=_source(row,'revenue');value=row.get('revenue')
                if (type(value) in (int,float) and math.isfinite(value) and value>=0
                        and meta.get('unit')=='TWD' and str(meta.get('url','')).startswith('https://')
                        and meta.get('basis') in REVENUE_BASES
                        and meta.get('period_start')==f'{year}-01-01'
                        and meta.get('period_end')==f'{year}-12-31'):
                    revenues.setdefault(year,(value,meta['url'],meta.get('provenance')))
            for field in FIELDS:
                if _numeric_present(row, field):
                    present[field].add(year)
                if str(year) in factors[field]:
                    continue
                record = _record(row, field, year)
                if record is not None:
                    from jobs.v26_six_factor_coverage import valid_record
                    if valid_record(record, year, field):
                        factors[field][str(year)] = record
    end=field_ends(today, current_year)['revenue_cagr']
    required=range(end-5,end+1)
    if str(end) not in factors['revenue_cagr'] and all(year in revenues for year in required):
        series=[revenues[year] for year in required]
        if series[0][0]>0 and len({r[1:] for r in series})==1:
            value=((series[-1][0]/series[0][0])**(1/5)-1)*100
            if math.isfinite(value):
                factors['revenue_cagr'][str(end)]={'value':value,'year':end,'source_url':series[0][1],
                    'unit':'PERCENT_POINTS','period_end':f'{end}-12-31'}
    result = inspect(symbol, factors, current_year=current_year, today=today)
    # Split each gap: a stored number without complete provenance, versus no
    # number at all. Always a subset of missing_years; coverage is unchanged.
    result['unproven_years'] = {field: [y for y in gaps if y in present[field]]
                                for field, gaps in result['missing_years'].items()}
    result['verified'] = False  # No full cross-source audit or company-period proof yet.
    result['status'] = 'provisional'
    result['source'] = 'NEON_EXISTING_DOCUMENTS'
    result['note'] = '既有 Neon 欄位初步比對；尚未核對全市場及來源報表，不得作為95%切換依據'
    return result


def read_stock(symbol):
    if not CODE.fullmatch(symbol):
        raise ValueError('限四碼台灣上市上櫃股票')
    keys = [prefix + symbol for prefix in PREFIXES]
    return from_documents(symbol, get_many(keys))
