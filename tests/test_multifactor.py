import copy,csv,io,time
from datetime import date,datetime
import pytest
from app.db import get,put
from app.services.multifactor import DEFAULT,validate,evaluate,annual_rows,save_settings,settings_for,rated_many
from app.services.annual_data import FIELDS,import_csv
TODAY=date(2026,11,6)
pytestmark=pytest.mark.usefixtures('taiwan_market')

@pytest.fixture(autouse=True)
def sample_action_coverage(verified_actions):
    verified_actions('2330.TW','2026-01-01','2026-12-31')
def annual():
    return {str(y):dict(eps=3,roe_pct=20,cash_yield_pct=6,cash_dividend_per_share=2,
        operating_cash_flow=200,capital_expenditure=50,cash_dividends_paid=100,revenue=100*1.1**(y-2015)) for y in range(2015,2026)}
def quote(symbol='2330.TW'):
    return dict(symbol=symbol,name='測試公司',kind='STOCK',price=110,adjusted_close=110,ma20=100,ma60=90,
        date=TODAY.isoformat(),currency='TWD',cached_at=time.time(),data_status='partial',adjustment_status='verified',
        history=[{'date':str(TODAY-__import__('datetime').timedelta(days=69-i)),
                  'close':80 if i<40 else 100 if i<69 else 110,'volume':1000} for i in range(70)])
def test_complete_strong_and_required_failure_watch():
    rows=annual();assert evaluate(quote(),DEFAULT,rows,TODAY)['grade']=='強力買'
    rows['2025']['eps']=1
    r=evaluate(quote(),DEFAULT,rows,TODAY)
    assert r['grade']=='觀望' and r['checks'][0]['passed'] is False

def test_five_year_eps_average_not_every_year():
    rows=annual();rows['2023']['eps']=0
    assert evaluate(quote(),DEFAULT,rows,TODAY)['checks'][1]['passed'] is True

def test_each_year_cash_flow_and_coverage():
    rows=annual();rows['2022']['capital_expenditure']=210
    r=evaluate(quote(),DEFAULT,rows,TODAY)
    assert r['checks'][5]['passed'] is False and r['checks'][6]['passed'] is False
    rows=annual();rows['2022']['cash_dividends_paid']=200
    assert evaluate(quote(),DEFAULT,rows,TODAY)['checks'][6]['passed'] is False

def test_cagr_five_year_needs_six_rows():
    rows=annual();r=evaluate(quote(),DEFAULT,rows,TODAY)
    assert r['checks'][7]['value']==pytest.approx(10)
    del rows['2020']
    assert evaluate(quote(),DEFAULT,rows,TODAY)['checks'][7]['value'] is None

def test_dividends_ten_years_no_gap():
    rows=annual();rows['2020']['cash_dividend_per_share']=0
    assert evaluate(quote(),DEFAULT,rows,TODAY)['checks'][3]['passed'] is False
    rows=annual();del rows['2016']
    assert evaluate(quote(),DEFAULT,rows,TODAY)['grade']=='資料不足'

def test_missing_block_and_available_capped_buy():
    q=quote();q['ma60']=None
    assert evaluate(q,DEFAULT,annual(),TODAY)['grade']=='資料不足'
    c=copy.deepcopy(DEFAULT);c['missing_policy']='available'
    assert evaluate(q,c,annual(),TODAY)['grade']=='買'

def test_quarter_eps_cannot_replace_annual():
    q=quote();q.update(eps=99,roe=.99,**{'yield':99})
    assert evaluate(q,DEFAULT,{},TODAY)['grade']=='資料不足'

def test_etf_uses_separate_rules_and_period_basis():
    q=quote();q.update(kind='ETF',expense_ratio=.001,expense_ratio_basis='annual_total_expense',
       volatility=10,yield_basis='trailing_paid_365d',**{'yield':5})
    assert evaluate(q,DEFAULT,{},TODAY)['grade']=='強力買'
    del q['yield_basis']
    assert evaluate(q,DEFAULT,{},TODAY)['grade']=='資料不足'

def test_settings_invalid_and_user_isolation():
    c=copy.deepcopy(DEFAULT);c['stock_rules'][0]['threshold']=4;save_settings('Ualice',c)
    assert settings_for('Ubob')['stock_rules'][0]['threshold']==1
    for change in [('daily_cap',11),('strong_score',60)]:
        c=copy.deepcopy(DEFAULT);c[change[0]]=change[1]
        with pytest.raises(ValueError):validate(c)
    c=copy.deepcopy(DEFAULT);c['stock_rules'][0]['weight']=float('nan')
    with pytest.raises(ValueError):validate(c)

def csv_text(rows):
    out=io.StringIO();w=csv.DictWriter(out,fieldnames=FIELDS);w.writeheader()
    for row in rows:w.writerow(row)
    return out.getvalue()

def test_annual_import_atomic_validation_and_isolation():
    valid=dict(year=2025,eps=3,source_url='https://example.com/report')
    import_csv('Ualice','2330',csv_text([valid]))
    assert annual_rows('Ualice','2330.TW')['2025']['eps']==3
    assert not annual_rows('Ubob','2330.TW')
    with pytest.raises(ValueError):import_csv('Ualice','2330',csv_text([valid,valid]))
    assert annual_rows('Ualice','2330.TW')['2025']['eps']==3
    with pytest.raises(ValueError):import_csv('Ualice','2330',csv_text([{**valid,'capital_expenditure':-3}]))
    with pytest.raises(ValueError):import_csv('Ualice','2330',csv_text([{**valid,'eps':'NaN'}]))

def test_batch_uses_personal_data_and_stale_momentum_blocked(monkeypatch):
    # Match the fixed quote/annual fixtures instead of letting them expire in CI.
    monkeypatch.setattr('app.services.multifactor.local_now',lambda:datetime.combine(TODAY,datetime.min.time()))
    monkeypatch.setattr('app.services.freshness.local_now',lambda:datetime.combine(TODAY,datetime.min.time()).replace(hour=19))
    put('annual:Ualice:2330.TW',annual())
    assert rated_many([quote()],'Ualice')[0]['rating']['grade']=='強力買'
    assert rated_many([quote()],'Ubob')[0]['rating']['grade']=='資料不足'
    q=quote();q['data_status']='stale'
    assert evaluate(q,DEFAULT,annual(),TODAY)['grade']=='資料不足'



def _mops_yield(value, year):
    return {'cash_yield_pct': value, 'field_sources': {'cash_yield_pct': {
        'provenance': 'MOPS_bulk_yield', 'unit': 'PERCENT_POINTS',
        'url': 'https://mopsov.twse.com.tw/server-java/t05st09sub', 'price_date': f'{year}-12-31',
        'price_source': 'TWSE_MI_INDEX', 'dividend_basis': 'resolved_cash_dividend_for_fiscal_year',
        'yield_basis': 'resolved_fiscal_year_dividend / unadjusted_year_end_close'}}}


def _finmind_yield(value):
    return {'cash_yield_pct': value, 'yield_basis': 'paid_calendar_year / unadjusted_year_end_close'}


def test_proven_mops_yield_replaces_finmind_paid_year_yield():
    from app.services.multifactor import annual_rows, value_for
    years = range(2021, 2026)
    docs = {'annual:shared:2330.TW': {'rows': {str(y): _finmind_yield(4.0) for y in years}},
            'financial:official:2330.TW': {'rows': {str(y): _mops_yield(6.0, y) for y in years}}}
    rows = annual_rows('u1', '2330.TW', documents=docs)
    row = rows['2025']
    assert row['cash_yield_pct'] == 6.0 and 'yield_basis' not in row
    assert row['field_sources']['cash_yield_pct']['provenance'] == 'MOPS_bulk_yield'
    assert value_for({}, rows, 'yield_avg', 5, date(2026, 12, 14)) == 6.0


def test_partial_mops_window_falls_back_to_whole_paid_year_window():
    from app.services.multifactor import annual_rows, value_for
    years = range(2021, 2026)
    docs = {'annual:shared:2330.TW': {'rows': {str(y): _finmind_yield(4.0) for y in years}},
            'financial:official:2330.TW': {'rows': {'2025': _mops_yield(6.0, 2025)}}}
    rows = annual_rows('u1', '2330.TW', documents=docs)
    assert rows['2025']['cash_yield_pct'] == 6.0
    assert value_for({}, rows, 'yield_avg', 5, date(2026, 12, 14)) == 4.0
    # Neither measure covers the window on its own: no average.
    del docs['annual:shared:2330.TW']['rows']['2021']
    docs['financial:official:2330.TW']['rows']['2021'] = _mops_yield(6.0, 2021)
    rows = annual_rows('u1', '2330.TW', documents=docs)
    assert value_for({}, rows, 'yield_avg', 5, date(2026, 12, 14)) is None


def test_personal_yield_keeps_priority_over_mops_and_drops_fallback():
    from app.services.multifactor import annual_rows
    docs = {'annual:shared:2330.TW': {'rows': {'2025': _finmind_yield(4.0)}},
            'financial:official:2330.TW': {'rows': {'2025': _mops_yield(6.0, 2025)}},
            'annual:u1:2330.TW': {'2025': {'cash_yield_pct': 7.0, 'source_url': 'https://example.test'}}}
    row = annual_rows('u1', '2330.TW', documents=docs)['2025']
    assert row['cash_yield_pct'] == 7.0 and 'cash_yield_pct_paid_year' not in row


def test_incomplete_mops_yield_proof_does_not_replace():
    from app.services.multifactor import annual_rows
    bad = _mops_yield(6.0, 2025)
    del bad['field_sources']['cash_yield_pct']['price_date']
    docs = {'annual:shared:2330.TW': {'rows': {'2025': _finmind_yield(4.0)}},
            'financial:official:2330.TW': {'rows': {'2025': bad}}}
    row = annual_rows('u1', '2330.TW', documents=docs)['2025']
    assert row['cash_yield_pct'] == 4.0 and row['yield_basis'].startswith('paid_calendar_year')


@pytest.mark.parametrize('key,value', [('dividend_basis', None), ('dividend_basis', 'paid'),
                                       ('yield_basis', 'paid_calendar_year / unadjusted_year_end_close')])
def test_mops_yield_without_fiscal_year_proof_does_not_replace(key, value):
    from app.services.multifactor import annual_rows
    bad = _mops_yield(6.0, 2025)
    meta = bad['field_sources']['cash_yield_pct']
    if value is None:
        del meta[key]
    else:
        meta[key] = value
    docs = {'annual:shared:2330.TW': {'rows': {'2025': _finmind_yield(4.0)}},
            'financial:official:2330.TW': {'rows': {'2025': bad}}}
    assert annual_rows('u1', '2330.TW', documents=docs)['2025']['cash_yield_pct'] == 4.0


def test_rating_check_names_yield_basis_and_mixed_windows():
    from app.services.multifactor import annual_rows, yield_window
    from app.services import data_quality
    today = date(2026, 12, 14)
    years = range(2021, 2026)
    docs = {'annual:shared:2330.TW': {'rows': {str(y): _finmind_yield(4.0) for y in years}},
            'financial:official:2330.TW': {'rows': {str(y): _mops_yield(6.0, y) for y in years}}}
    rows = annual_rows('u1', '2330.TW', documents=docs)
    assert yield_window(rows, 5, today) == (6.0, 'resolved_fiscal_year_dividend / unadjusted_year_end_close')
    docs['financial:official:2330.TW']['rows'] = {'2025': _mops_yield(6.0, 2025)}
    rows = annual_rows('u1', '2330.TW', documents=docs)
    assert yield_window(rows, 5, today) == (4.0, 'paid_calendar_year / unadjusted_year_end_close')
    # Every cell filled, but neither basis covers the whole window.
    del docs['annual:shared:2330.TW']['rows']['2021']
    docs['financial:official:2330.TW']['rows']['2021'] = _mops_yield(6.0, 2021)
    rows = annual_rows('u1', '2330.TW', documents=docs)
    assert yield_window(rows, 5, today) == (None, 'mixed_basis')
    rating = {'checks': [{'metric': 'yield_avg', 'label': '殖利率', 'passed': None, 'years': 5,
                          'required': True, 'through_year': 2025, 'basis': 'mixed_basis'}]}
    labels = data_quality.report({'symbol': '2330.TW'}, rows, rating, lambda k, d=None: d)
    label = labels['rule_fields'][0]
    assert '口徑不一致' in label['reason'] and label['missing_years'] == []


def test_paid_year_fallback_keeps_unlabelled_personal_values_compatible():
    from app.services.multifactor import annual_rows, yield_window
    years = range(2021, 2026)
    docs = {'annual:shared:2330.TW': {'rows': {str(y): _finmind_yield(4.0) for y in years}},
            'financial:official:2330.TW': {'rows': {'2025': _mops_yield(6.0, 2025)}},
            'annual:u1:2330.TW': {'2023': {'cash_yield_pct': 7.0, 'source_url': 'https://example.test'}}}
    rows = annual_rows('u1', '2330.TW', documents=docs)
    value, basis = yield_window(rows, 5, date(2026, 12, 14))
    assert basis == 'paid_calendar_year / unadjusted_year_end_close'
    assert value == pytest.approx((4.0 * 4 + 7.0) / 5)


def test_yield_basis_labels_for_display():
    from app.services.multifactor import YIELD_BASIS_LABELS, yield_basis_of, MOPS_YIELD_BASIS
    assert yield_basis_of(_finmind_yield(4.0)) == 'paid_calendar_year / unadjusted_year_end_close'
    assert yield_basis_of(_mops_yield(6.0, 2025)) == MOPS_YIELD_BASIS
    assert yield_basis_of({}) is None
    assert {'mixed_basis', 'missing', 'unspecified', MOPS_YIELD_BASIS} <= set(YIELD_BASIS_LABELS)
