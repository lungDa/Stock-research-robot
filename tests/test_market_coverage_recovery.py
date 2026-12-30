"""Isolated regressions for market coverage, source proof and bounded backfill."""
from datetime import date, datetime
import time
from unittest.mock import Mock

from app.db import get, put
from app.services.market_coverage import (REGISTRY_SOURCES, cached_target_price,
    merge_date_snapshot, verified_market_symbols)
from app.services.rolling_coverage import accumulate
from app.services.freshness import TAIPEI, local_now

DAY=date(2026,11,27)


def registry_doc(market,codes,now):
    return {'at':now,'source':REGISTRY_SOURCES[market],'scope':'OFFICIAL_COMPANY_REGISTRY',
            'data':{c:{'kind':'STOCK','name':c} for c in codes}}


def seed_registry(tw=('2330',),two=('6488',)):
    now=time.time()
    for market,codes in [('TW',tw),('TWO',two)]:
        put('official:catalog:'+market,registry_doc(market,codes,now))
    symbols=sorted([c+'.TW' for c in tw]+[c+'.TWO' for c in two])
    common={'at':now,'verified':True,'method':'OFFICIAL_COMPANY_REGISTRY'}
    put('v26:universe:verified_symbols',{**common,'symbols':symbols})
    put('v26:universe:audit',common)
    return symbols


def quote(code,day=DAY,close=100):
    return {'date':str(day),'close':close,'name':code}


def backup(symbol,day=DAY,source='FinMind / TaiwanStockPrice'):
    return {'symbol':symbol,'date':str(day),'price':100,'name':symbol,
            'price_basis':'未還原收盤價','source':source,'data_status':'partial'}


def test_partial_date_merge_preserves_existing_and_never_mixes_days():
    old={'2330':quote('2330'),'2412':quote('2412'),'_meta':{'complete':True}}
    incoming={'2330':quote('2330',close=101),'6488':quote('6488',day=date(2026,11,26)),
              '_meta':{'complete':False}}
    result=merge_date_snapshot(old,incoming,DAY)
    assert set(result)=={'2330','2412','_meta'} and result['2330']['close']==101
    assert not result['_meta']['complete']
    incoming['_meta']['complete']=True
    assert set(merge_date_snapshot(old,incoming,DAY))=={'2330','_meta'}


def test_taiwan_partial_snapshot_supplemented_without_overwriting_primary(monkeypatch):
    from jobs import recommend
    from app.providers import taiwan_official as provider
    put('recommendations:prices:TW:'+str(DAY),{'2412':quote('2412'),'_meta':{'complete':True}})
    monkeypatch.setattr(provider,'snapshot',lambda m,**k:{'2330':quote('2330',close=110),'_meta':{'complete':False}} if m=='TW' else {})
    monkeypatch.setattr(provider,'dated_tw_snapshot',lambda day:{'2330':quote('2330',close=100),'2303':quote('2303'),'_meta':{'complete':False}})
    rows=recommend.ranking_snapshots(DAY)['TW']
    assert rows['2330']['close']==110 and '2412' in rows and '2303' in rows
    assert rows['_meta']['complete'] is False


def test_exact_date_market_backup_rejects_stale_unattributed_and_wrong_symbol():
    for wrong in [backup('2330.TW',date(2026,11,26)), backup('2330.TW',source='Yahoo'),
                  backup('2330.TWO'),{**backup('2330.TW'),'data_status':'stale'},
                  {**backup('2330.TW'),'price_basis':'還原價'}]:
        assert cached_target_price('2330.TW',DAY,wrong) is None
    assert cached_target_price('2330.TW',DAY,backup('2330.TW'))['close']==100


def test_registry_and_same_day_backup_recover_missing_rank_data():
    from app.services.market_recommendations import collect
    seed_registry(('2330','2412','2303'),('6488',))
    put('twdaily:quote:2412.TW',backup('2412.TW'))
    put('twdaily:quote:2303.TW',backup('2303.TW',date(2026,11,26)))
    items,stats=collect(['2330.TW','2412.TW','2303.TW','6488.TWO'],
        {'TW':{'2330':quote('2330')},'TWO':{'6488':quote('6488')}},DAY,'public',time.monotonic()+10)
    assert len(items)==3 and stats['registry_classified']==4
    assert stats['backup_quotes']==1 and stats['missing_price_symbols']==['2303.TW']
    assert stats['missing_price']==1 and stats['stock_quotes']==3


def test_catalog_reconciles_exact_market_set_and_rejects_stale():
    symbols=seed_registry()
    assert verified_market_symbols(get)==symbols
    put('v26:universe:verified_symbols',{**get('v26:universe:verified_symbols'),'symbols':['2330.TW']})
    assert verified_market_symbols(get)==[]


def test_rolling_observations_dedupe_expire_and_never_verify():
    now=1000000
    row={'six_known':5,'six_expected':31,'missing_by_factor':{'eps':3}}
    syms=['2330.TW','6488.TWO']
    first=accumulate({},syms,{'2330.TW':row},2026,now,True)
    second=accumulate(first,syms,{'6488.TWO':row},2026,now+1,True)
    assert second['summary']['audited_symbols']==2
    assert second['summary']['market_complete'] and second['summary']['verified'] is False
    assert second['summary']['known_items']==10
    third=accumulate(second,syms,{'2330.TW':{**row,'six_known':7}},2026,now+2,True)
    assert third['summary']['known_items']==12
    assert third['entries']['2330.TW']['waiting_since']==now
    assert third['summary']['unproven_split_symbols']==0
    split=accumulate(third,syms,{'6488.TWO':{**row,'unproven_by_factor':{'eps':2}}},2026,now+3,True)
    tw=split['summary']['markets']
    assert split['summary']['unproven_split_symbols']==1
    assert sum(m['unproven_by_factor_audited'].get('eps',0) for m in tw.values())==2
    same=['2330.TW','2317.TW']
    mixed=accumulate({},same,{'2330.TW':row,'2317.TW':{**row,'unproven_by_factor':{'eps':0}}},2026,now,True)
    tw=mixed['summary']['markets']['TW']
    assert tw['audited_symbols']==2 and tw['unproven_split_symbols']==1
    assert tw['unproven_by_factor_audited']=={'eps':0} and tw['missing_by_factor_audited']=={'eps':6}
    expired=accumulate(third,syms,{},2026,now+7*86400+3,True)
    assert expired['summary']['audited_symbols']==0 and expired['summary']['coverage_ratio_market'] is None


def test_diagnostic_rotates_and_persists_market_progress(monkeypatch):
    from jobs import v26_market_coverage as job
    symbols=seed_registry(tuple(str(c) for c in range(1000,1090)),('6488',))
    one=job.run()['rolling']
    assert one['audited_symbols']==80 and one['unassessed_symbols']==11
    two=job.run()['rolling']
    assert two['audited_symbols']==len(symbols) and two['market_complete']
    assert two['verified'] is False and get('v26:coverage:verified') is None


def test_market_price_gap_uses_one_budgeted_slot_and_keeps_personal(monkeypatch):
    from jobs import refresh_tw_prices as job
    seed_registry(('2330','2412','2303'),('6488',))
    now=local_now();target=now.date()
    monkeypatch.setattr('app.services.trading_calendar.expected_close',lambda *a:target)
    monkeypatch.setenv('FINMIND_TOKEN','test')
    monkeypatch.setenv('ANNUAL_SYMBOLS','2330.TW')
    monkeypatch.setattr(job,'member_users',lambda:[])
    monkeypatch.setattr(job,'requested',lambda:{})
    put('market:price_gaps:'+str(target),{'at':time.time(),'target_date':str(target),'symbols':['2412.TW','2303.TW']})
    put('twdaily:quote:2412.TW',backup('2412.TW',target))
    calls=[]
    def fetch(url,params,**kw):
        calls.append(params['data_id'])
        return {'status':200,'data':[{'stock_id':params['data_id'],'date':str(target),'close':100}]}
    monkeypatch.setattr(job,'fetch_json',fetch)
    outcome=job.run()
    assert calls==['2330','2303'] and outcome['market_gap_requests']==1
    assert outcome['tw_price_requests']==2


def test_official_market_cohort_keeps_checkpoint_after_metadata_only(monkeypatch):
    from jobs import refresh_tw_financials as job
    from tests.test_mopsfin import CATALOG
    seed_registry(('2330','2412'),('6488',))
    monkeypatch.setenv('MOPS_MARKET_BATCH','1')
    monkeypatch.setenv('ANNUAL_SYMBOLS','')
    monkeypatch.setattr(job,'requested',lambda:{})
    monkeypatch.setattr(job,'member_users',lambda:[])
    loader=Mock(return_value=CATALOG)
    monkeypatch.setattr(job,'request',loader)
    outcome=job.run(max_requests=1)
    assert outcome['scope']=='market_cohort' and outcome['official_requests']==1
    assert get('mopsfin:market_batch')['symbols']
    assert get('mopsfin:market_batch:cursor')['value']==0


def test_paid_dividend_zero_counts_as_available_only_with_source_proof():
    from app.services.v26_coverage_adapter import from_documents
    row={'cash_dividends_paid':0,'field_sources':{'cash_dividends_paid':{
        'unit':'TWD','url':'https://example.test','period_start':'2025-01-01','period_end':'2025-12-31',
        'basis':'reported_full_year_cash_dividend_outflow'}}}
    key='cashflow:official:2330.TW'
    docs={key:{'rows':{'2025':row}}}
    assert 2025 not in from_documents('2330.TW',docs,2026)['missing_years']['cash_dividend_years']
    row['field_sources']={}
    assert 2025 in from_documents('2330.TW',docs,2026)['missing_years']['cash_dividend_years']


def test_revenue_cagr_requires_six_consecutive_proved_years():
    from app.providers.annual_free import TW_DATASETS,taiwan_rows
    from app.services.v26_coverage_adapter import from_documents
    feeds={TW_DATASETS[0]:[{'stock_id':'2330','date':f'{y}-{q}','type':'Revenue','value':100}
                            for y in range(2020,2026) for q in ('03-31','06-30','09-30','12-31')]}
    coverage={TW_DATASETS[0]:[{'start':'2020-01-01','end':'2025-12-31'}]}
    rows=taiwan_rows('2330.TW',feeds,date(2026,11,27),coverage)
    assert rows['2025']['field_sources']['revenue']['period_end']=='2025-12-31'
    doc={'annual:shared:2330.TW':{'rows':rows}}
    assert not from_documents('2330.TW',doc,2026)['missing_years']['revenue_cagr']
    del rows['2022']
    assert from_documents('2330.TW',doc,2026)['missing_years']['revenue_cagr']==[2025]



def test_background_annual_market_rejects_demo_csv_when_registry_unverified(monkeypatch):
    from jobs import refresh_annual as job
    from app.providers import universe
    monkeypatch.setenv('FINMIND_TOKEN','test')
    monkeypatch.setenv('ANNUAL_UNIVERSE_BATCH','1')
    monkeypatch.setenv('ANNUAL_REQUIRE_VERIFIED_MARKET','1')
    monkeypatch.setenv('ANNUAL_SYMBOLS','')
    monkeypatch.setattr(job,'member_users',lambda:[])
    monkeypatch.setattr('app.services.data_queue.requested',lambda:{})
    loader=Mock(side_effect=AssertionError('demo universe not allowed'))
    monkeypatch.setattr(universe,'load',loader)
    result=job.run()
    assert result['reason']=='no_symbols'
    loader.assert_not_called()


def test_whole_market_pass_gives_fixed_denominator_and_daily_point(monkeypatch):
    from jobs import v26_market_coverage as job
    symbols=seed_registry(tuple(str(c) for c in range(1000,1090)),('6488',))
    monkeypatch.setenv('COVERAGE_BATCH_LIMIT','all')
    rolling=job.run()['rolling']
    assert rolling['audited_symbols']==len(symbols) and rolling['market_complete']
    assert rolling['verified'] is False and get('v26:coverage:verified') is None
    days=get('v27:coverage:daily_history')['days']
    assert len(days)==1 and set(days[0]['markets'])=={'TW','TWO'}


def test_rolling_missing_by_year_counts_only_rows_with_year_detail():
    now = 1_800_000_000
    syms = ['2330.TW', '2317.TW', '6488.TWO']
    base = {'six_known': 28, 'six_expected': 31, 'missing_by_factor': {'cash_dividend_years': 2, 'eps': 1}}
    rows = {
        '2330.TW': {**base, 'missing_years': {'cash_dividend_years': [2016, 2017], 'eps': [2025]}},
        '2317.TW': {**base, 'missing_years': {'cash_dividend_years': [2016, 'bad']}},
        '6488.TWO': dict(base),   # stored before the per-year field existed
    }
    out = accumulate({}, syms, rows, 2026, now, True)['summary']['markets']
    assert out['TW']['missing_by_year_audited'] == {'cash_dividend_years': {'2016': 2, '2017': 1}, 'eps': {'2025': 1}}
    assert out['TW']['year_split_symbols'] == 2
    assert out['TWO']['missing_by_year_audited'] == {} and out['TWO']['year_split_symbols'] == 0
    # Year detail never changes the coverage ratio itself.
    assert out['TW']['coverage_ratio_audited'] == round(56 / 62, 4)


def test_pre_listing_items_are_counted_but_never_change_the_gate_ratio():
    from jobs.v26_market_coverage import pre_listing
    six = {'missing_years': {'cash_dividend_years': [2016, 2017, 2018, 2024], 'eps': [2021],
                             'revenue_cagr': [2025]}}
    # Listed 2019: dividend years 2016-2018 and nothing else are pre-listing.
    assert pre_listing(six, 2019, 2026) == {'expected': 3, 'missing': 3}
    assert pre_listing(six, 2022, 2026) == {'expected': 6 + 1 * 4, 'missing': 3 + 1}
    assert pre_listing(six, None, 2026) is None
    now = 1_800_000_000
    rows = {'2330.TW': {'six_known': 27, 'six_expected': 31, 'missing_by_factor': {'cash_dividend_years': 4},
                        'pre_listing': {'expected': 3, 'missing': 3}},
            '2317.TW': {'six_known': 31, 'six_expected': 31, 'missing_by_factor': {},
                        'pre_listing': {'expected': 2, 'missing': 0}},
            '1101.TW': {'six_known': 30, 'six_expected': 31, 'missing_by_factor': {'eps': 1},
                        'pre_listing': {'expected': 1, 'missing': 5}}}   # invalid: ignored
    tw = accumulate({}, list(rows), rows, 2026, now, True)['summary']['markets']['TW']
    assert tw['coverage_ratio_audited'] == round(88 / 93, 4)
    assert tw['listing_known_symbols'] == 2
    assert (tw['pre_listing_expected_items'], tw['pre_listing_missing_items']) == (5, 3)
    # Only the two stocks with a valid listing split (58/62); 1101 is not mixed in.
    assert (tw['listing_subset_known_items'], tw['listing_subset_expected_items']) == (58, 62)
    assert tw['coverage_ratio_listing_subset'] == round(58 / 62, 4)
    assert tw['pre_listing_known_items'] == 2
    assert tw['coverage_ratio_listed_years'] == round((58 - 2) / (62 - 5), 4)


def test_registry_keeps_listing_date_outside_identity():
    from jobs import v26_official_catalog as catalog
    rows = [{'公司代號': '2330', '公司名稱': '台積電', '上市日期': '19940905'},
            {'SecuritiesCompanyCode': '6488', 'CompanyName': '環球晶', 'DateOfListing': '20150925'},
            {'公司代號': '1101', '公司名稱': '台泥', '上市日期': '1962020'}]
    found = catalog.parse_companies(rows)
    assert found['2330'] == {'kind': 'STOCK', 'name': '台積電', 'listed': '1994-09-05'}
    assert found['6488']['listed'] == '2015-09-25'
    assert found['1101'] == {'kind': 'STOCK', 'name': '台泥'}


def test_missing_price_reasons_keep_no_close_and_other_dates_through_backup(monkeypatch):
    """The TW dated backup must not drop the primary's no-close list, and a
    code listed only under another date is reported as such."""
    from jobs import recommend
    from app.providers import taiwan_official as provider
    from app.services.market_recommendations import missing_price_reason
    tw={'2330':quote('2330'),'1101':quote('1101',day=date(2026,11,26)),
        '_meta':{'complete':False,'no_close':{'2412':str(DAY)}}}
    monkeypatch.setattr(provider,'snapshot',lambda m,**k:tw if m=='TW' else {'_meta':{}})
    monkeypatch.setattr(provider,'dated_tw_snapshot',lambda day:{'2303':quote('2303'),'_meta':{'complete':False}})
    snaps=recommend.ranking_snapshots(DAY)
    assert get('recommendations:prices:TW:'+str(DAY))['_meta']['no_close']=={'2412':str(DAY)}
    catalog={'2412':{},'1101':{},'9999':{}}
    assert missing_price_reason(snaps['TW'],'2412',DAY,catalog)==('no_close_on_target','in_registry')
    assert missing_price_reason(snaps['TW'],'1101',DAY,catalog)==('snapshot_other_date','in_registry')
    assert missing_price_reason(snaps['TW'],'9999',DAY,catalog)==('absent_from_snapshot','in_registry')
    assert missing_price_reason(snaps['TW'],'8888',DAY,catalog)==('absent_from_snapshot','not_in_registry')
    assert missing_price_reason(snaps['TWO'],'6488',DAY,{})==('snapshot_unavailable','registry_unavailable')


def test_cut_short_tpex_file_is_supplemented_by_dated_report_and_counted(monkeypatch):
    """ranking_snapshots -> collect: a partial TPEx file is filled from the
    dated report, and the remaining gaps are counted with their reasons."""
    from jobs import recommend
    from app.providers import taiwan_official as provider
    from app.services.market_recommendations import collect
    seed_registry(('2330',),('6488','7402','8069','5555'))
    two={'6488':quote('6488'),'_meta':{'complete':False,'no_close':{'5555':str(DAY)}}}
    monkeypatch.setattr(provider,'snapshot',lambda m,**k:{'2330':quote('2330'),'_meta':{'complete':True}} if m=='TW' else two)
    monkeypatch.setattr(provider,'dated_tpex_snapshot',lambda day:{'7402':quote('7402'),'_meta':{'complete':False}})
    snaps=recommend.ranking_snapshots(DAY)
    assert set(snaps['TWO'])-{'_meta'}=={'6488','7402'}
    items,stats=collect(['2330.TW','6488.TWO','7402.TWO','8069.TWO','5555.TWO','9999.TWO'],snaps,DAY,'public',time.monotonic()+10)
    assert stats['snapshot_quotes']==3
    # 8069 is absent, 5555 was listed without a close; 9999 (not a known
    # stock) never reaches the price check.
    assert stats['missing_price_reasons']=={'TWO:absent_from_snapshot':1,'TWO:no_close_on_target':1}
    assert stats['missing_price_registry']=={'TWO:in_registry':2}


def test_partial_merge_keeps_same_day_no_close_across_rounds():
    first={'2330':quote('2330'),'_meta':{'complete':False,'no_close':{'2412':str(DAY),'1101':'2026-11-26'}}}
    saved=merge_date_snapshot({},first,DAY)
    assert saved['_meta']['no_close']=={'2412':str(DAY)}
    # Second, cut-short response without 2412: the evidence stays.
    again=merge_date_snapshot(saved,{'1301':quote('1301'),'_meta':{'complete':False}},DAY)
    assert again['_meta']['no_close']=={'2412':str(DAY)}
    # A later valid close removes it; a complete response is authoritative.
    traded=merge_date_snapshot(again,{'2412':quote('2412'),'_meta':{'complete':False}},DAY)
    assert 'no_close' not in traded['_meta']
    full=merge_date_snapshot(again,{'2330':quote('2330'),'_meta':{'complete':True}},DAY)
    assert 'no_close' not in full['_meta']


def tpex_report(day, rows, managed_date=None):
    roc = f'{day.year - 1911}/{day.month:02d}/{day.day:02d}'
    fields = ['代號', '名稱', '收盤', '漲跌']
    return {'date': day.strftime('%Y%m%d'), 'stat': 'ok', 'tables': [
        {'title': '上櫃股票行情', 'date': roc, 'totalCount': len(rows), 'fields': fields,
         'data': [[c, 'N' + c, p, '+0.1'] for c, p in rows]},
        {'title': '管理股票', 'date': managed_date or roc, 'totalCount': 1, 'fields': fields,
         'data': [['5556', 'M', '12.00', '0']]}]}


def test_real_dated_tpex_path_into_collect(monkeypatch, no_live_tpex_dated_report):
    """HTTP payload -> parse_tpex_rows -> dated_tpex_snapshot -> ranking_snapshots
    -> collect. Primary close wins on overlap; no-close rows are kept as
    evidence; the managed-stock table is used only with the same date."""
    from jobs import recommend
    from app.providers import taiwan_official as provider, year_end_close as yc
    from app.services.market_recommendations import collect
    monkeypatch.setattr(provider, 'dated_tpex_snapshot', no_live_tpex_dated_report)
    seed_registry(('2330',), ('6488', '7402', '5555', '5556', '8069'))
    payloads = [tpex_report(DAY, [('6488', '999.00'), ('7402', '68.30'), ('5555', '---')])]
    monkeypatch.setattr(yc, '_get_json', lambda url, params, session=None: payloads[0])
    two = {'6488': quote('6488', close=500), '_meta': {'complete': False}}
    monkeypatch.setattr(provider, 'snapshot', lambda m, **k: {'2330': quote('2330'), '_meta': {'complete': True}} if m == 'TW' else two)
    snaps = recommend.ranking_snapshots(DAY)
    assert snaps['TWO']['6488']['close'] == 500 and snaps['TWO']['7402']['close'] == 68.3
    assert snaps['TWO']['5556']['close'] == 12.0
    assert snaps['TWO']['_meta']['dated_no_close'] == ['5555']   # Listed, no trade: an answer.
    items, stats = collect(['6488.TWO', '7402.TWO', '5555.TWO', '5556.TWO', '8069.TWO'], snaps, DAY, 'public', time.monotonic() + 10)
    assert stats['snapshot_quotes'] == 3
    assert stats['missing_price_reasons'] == {'TWO:no_close_on_target': 1, 'TWO:absent_from_snapshot': 1}


def test_dated_tpex_rejects_other_dates_and_does_not_cache_an_empty_day(monkeypatch, no_live_tpex_dated_report):
    import pytest
    from app.providers import year_end_close as yc
    other = date(2026, 11, 26)
    roc_other = f'{other.year - 1911}/{other.month:02d}/{other.day:02d}'
    monkeypatch.setattr(yc, '_get_json', lambda url, params, session=None: tpex_report(DAY, [('7402', '68.30')], managed_date=roc_other))
    with pytest.raises(ValueError):
        no_live_tpex_dated_report(DAY)
    put('official:dated_tpex_snapshot:' + str(DAY) + ':failure', {'until': 0})
    empty = tpex_report(DAY, [])
    empty['tables'][0]['totalCount'] = 0
    empty['tables'][1]['data'] = []
    monkeypatch.setattr(yc, '_get_json', lambda url, params, session=None: empty)
    with pytest.raises(ValueError):
        no_live_tpex_dated_report(DAY)    # not published yet: nothing cached
    assert get('official:dated_tpex_snapshot:' + str(DAY)) is None
    put('official:dated_tpex_snapshot:' + str(DAY) + ':failure', {'until': 0})
    monkeypatch.setattr(yc, '_get_json', lambda url, params, session=None: tpex_report(DAY, [('7402', '68.30')]))
    assert no_live_tpex_dated_report(DAY)['7402']['close'] == 68.3


def test_complete_primary_replaces_stale_no_close_in_diagnostics(monkeypatch):
    from jobs import recommend
    from app.providers import taiwan_official as provider
    from app.services.market_recommendations import missing_price_reason
    put('recommendations:prices:TW:' + str(DAY), {'2330': quote('2330'), '_meta': {'complete': True, 'no_close': {'2412': str(DAY)}}})
    monkeypatch.setattr(provider, 'snapshot', lambda m, **k: {'2330': quote('2330'), '_meta': {'complete': True}} if m == 'TW' else {'_meta': {}})
    snaps = recommend.ranking_snapshots(DAY)
    assert missing_price_reason(snaps['TW'], '2412', DAY, {'2412': {}}) == ('absent_from_snapshot', 'in_registry')


def test_target_is_read_on_listed_years_across_both_markets():
    """BOSS 2026-12-22: the 95% target uses listed years only; the old ratio stays alongside."""
    now = 1_800_000_000
    rows = {'2330.TW': {'six_known': 27, 'six_expected': 31, 'missing_by_factor': {'cash_dividend_years': 3},
                        'pre_listing': {'expected': 3, 'missing': 3}},
            '6488.TWO': {'six_known': 25, 'six_expected': 31, 'missing_by_factor': {'eps': 6},
                         'pre_listing': {'expected': 6, 'missing': 5}},
            '1101.TW': {'six_known': 31, 'six_expected': 31, 'missing_by_factor': {}}}  # No listing split.
    summary = accumulate({}, list(rows), rows, 2026, now, True)['summary']
    assert summary['target_ratio'] == 0.95 and summary['target_basis'] == 'listed_years'
    assert summary['listing_known_symbols'] == 2
    # TW 2330: 27 known of 31, 3 pre-listing all missing -> 27/28. TWO 6488: 25-1 of 31-6 -> 24/25.
    assert (summary['listed_years_known_items'], summary['listed_years_expected_items']) == (27 + 24, 28 + 25)
    assert summary['coverage_ratio_listed_years'] == round(51 / 53, 4)
    assert summary['coverage_ratio_audited'] == round(83 / 93, 4)  # Old full-denominator figure kept.
    empty = accumulate({}, ['1101.TW'], {'1101.TW': rows['1101.TW']}, 2026, now, True)['summary']
    assert empty['coverage_ratio_listed_years'] is None  # No listing split anywhere: unknown, not 100%.
    # A split whose every year is pre-listing leaves no listed-year denominator: unknown too.
    only_pre = {'9999.TW': {'six_known': 0, 'six_expected': 4, 'missing_by_factor': {'eps': 4},
                            'pre_listing': {'expected': 4, 'missing': 4}}}
    assert accumulate({}, list(only_pre), only_pre, 2026, now, True)['summary']['coverage_ratio_listed_years'] is None


def test_daily_history_keeps_the_listed_years_ratio():
    from jobs.v26_market_coverage import daily_history
    summary = {'market_complete': True, 'universe_verified': True, 'coverage_ratio_market': 0.93,
               'coverage_ratio_listed_years': 0.985,
               'markets': {'TW': {'coverage_ratio_audited': 0.92, 'coverage_ratio_listed_years': 0.987}}}
    day = daily_history({}, summary, '2026-12-22')['days'][-1]
    assert day['coverage_ratio_listed_years'] == 0.985
    assert day['markets']['TW']['coverage_ratio_listed_years'] == 0.987


def test_dated_tpex_report_keeps_otc_etfs_but_year_end_parse_stays_stocks_only(monkeypatch, no_live_tpex_dated_report):
    """2026-12-29: the dated TPEx report dropped every OTC ETF (four-digit ids only), so its
    share of the ranking universe (which lists 00-funds) stayed ~86% and the early build
    never started. The dated report now takes the same ids as the universe."""
    from app.providers import year_end_close as yc
    payload = tpex_report(DAY, [('6488', '532.00'), ('00679B', '26.25'), ('006201', '20.10'), ('7402', '68.30')])
    monkeypatch.setattr(yc, '_get_json', lambda url, params, session=None: payload)
    snap = no_live_tpex_dated_report(DAY)
    assert {'6488', '00679B', '006201', '7402'} <= set(snap)
    closes, _, _ = yc.parse_tpex_rows(payload, DAY)
    assert '00679B' not in closes and '6488' in closes


def test_only_a_no_trade_dash_counts_as_no_close_in_the_dated_report(monkeypatch, no_live_tpex_dated_report):
    """A garbled close is neither a price nor an answer: it must not count toward readiness."""
    from app.providers import year_end_close as yc
    payload = tpex_report(DAY, [('6488', '532.00'), ('7402', '---'), ('8069', 'N/A'), ('00679B', '0.00')])
    monkeypatch.setattr(yc, '_get_json', lambda url, params, session=None: payload)
    meta = no_live_tpex_dated_report(DAY)['_meta']
    assert set(meta['no_close']) == {'7402'} and meta['malformed_close'] == 2
    assert set(yc.parse_tpex_rows(payload, DAY)[2]) == {'7402', '8069'}   # Year-end view unchanged.
