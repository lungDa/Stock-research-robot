from datetime import date
from unittest.mock import Mock
import pandas as pd
import pytest
from app.providers import taiwan_official as official
from app.providers import market
from app.services.analysis import enrich
from app.db import get, put
pytestmark=pytest.mark.usefixtures('taiwan_market')

@pytest.mark.parametrize('raw',['115/11/05','1151105','20261105','2026-11-05'])
def test_dates(raw): assert official.trading_date(raw)=='2026-11-05'

def test_twse_month_price_commas_and_no_trade():
    rows=official.parse_month({'fields':['日期','成交股數','收盤價'],'data':[['115/10/01','20,666,092','2,510.00'],['115/10/02','0','--']]},'TW')
    assert rows==[{'date':'2026-10-01','close':2510.,'volume':20666092.}]

def test_tpex_month_thousands_of_shares():
    rows=official.parse_month({'tables':[{'fields':['日 期','成交仟股','收盤'],'data':[['115/10/01','24,330','1,085.00']]}]},'TWO')
    assert rows[0]['volume']==24330000 and rows[0]['close']==1085

def test_unknown_schema_not_silent_empty():
    with pytest.raises(ValueError): official.parse_month({'fields':['wrong'],'data':[['x']]},'TW')

def test_shared_snapshot_once(monkeypatch):
    loader=Mock(return_value=[{'Date':'1151105','Code':'2330','Name':'台積電','ClosingPrice':'2,000'},{'Date':'1151105','Code':'2412','Name':'中華電','ClosingPrice':'130'}])
    monkeypatch.setattr(official,'_request',loader)
    assert official.snapshot('TW')['2330']['close']==2000
    assert official.snapshot('TW')['2412']['close']==130
    assert loader.call_count==1

def test_tpex_snapshot_schema(monkeypatch):
    calls=[]
    def request(*a,**k):
        calls.append(k)
        return [{'Date':'1151105','SecuritiesCompanyCode':'6488','CompanyName':'環球晶','Close':'500'}]
    monkeypatch.setattr(official,'_request',request)
    assert official.snapshot('TWO')['6488']['name']=='環球晶'
    # Interactive callers keep the short default budget.
    assert calls==[{}]


def test_tpex_background_snapshot_waits_longer(monkeypatch):
    calls=[]
    def request(*a,**k):
        calls.append(k)
        return [{'Date':'1151105','SecuritiesCompanyCode':'6488','CompanyName':'環球晶','Close':'500'}]
    monkeypatch.setattr(official,'_request',request)
    official.snapshot('TWO',background=True)
    # TPEx is slow to answer GitHub runners: scheduled jobs wait longer;
    # the ranking job has room for the whole ~5.3 MB file.
    assert calls==[{'seconds':20,'socket_timeout':(5,15)}]
    from app.db import put
    put('official:snapshot:TWO',{'at':0,'data':{}})
    official.snapshot('TWO',background=True,seconds=45)
    assert calls[-1]=={'seconds':45,'socket_timeout':(5,15)}


def test_twse_background_snapshot_keeps_default(monkeypatch):
    calls=[]
    def request(*a,**k):
        calls.append(k)
        return [{'Date':'1151105','Code':'2330','Name':'台積電','ClosingPrice':'2,000'}]
    monkeypatch.setattr(official,'_request',request)
    official.snapshot('TW',background=True)
    assert calls==[{}]

def test_failure_cached_without_repeated_network(monkeypatch):
    loader=Mock(side_effect=RuntimeError('blocked'))
    for _ in range(2):
        with pytest.raises(RuntimeError): official.cached('test-failure',10,loader)
    assert loader.call_count==1

def test_official_routing_never_calls_yahoo(monkeypatch):
    yahoo=Mock(side_effect=AssertionError('must not use Yahoo'))
    monkeypatch.setattr(market.yf,'Ticker',yahoo)
    monkeypatch.setattr(official,'fetch',lambda symbol:{'symbol':symbol})
    assert market.fetch('2330')=={'symbol':'2330.TW'}
    assert market.fetch('00679B.TWO')=={'symbol':'00679B.TWO'}
    assert yahoo.call_count==0

def test_snapshot_survives_month_failure(monkeypatch):
    monkeypatch.setattr(official,'snapshot',lambda m:{'2412':{'date':'2026-11-05','close':130,'name':'中華電'}})
    monkeypatch.setattr(official,'catalog',lambda m:{'2412':{'kind':'STOCK','name':'中華電'}})
    monkeypatch.setattr(official,'month',Mock(side_effect=RuntimeError('history offline')))
    d=enrich(official.fetch('2412.TW'))
    assert d['price']==130 and d['ma20'] is None and not d['swing']['matched']
    assert d['eps'] is None and d['data_status']=='partial' and d['source']=='臺灣證券交易所 TWSE'

def test_raw_split_disables_signal():
    rows=[{'date':x.date().isoformat(),'close':100 if i<65 else 25,'volume':1000} for i,x in enumerate(pd.date_range(end=__import__('app.services.freshness',fromlist=['local_now']).local_now().date(),periods=70))]
    d=enrich(official.build_result('0050.TW',rows,{'kind':'ETF'},[]))
    assert d['ma20'] is None and d['volatility'] is None and not d['swing']['matched']

def test_sufficient_history_computes_moving_averages(verified_actions):
    rows=[{'date':x.date().isoformat(),'close':100+i,'volume':1000} for i,x in enumerate(pd.date_range(end=__import__('app.services.freshness',fromlist=['local_now']).local_now().date(),periods=70))]
    verified_actions('2330.TW',rows[0]['date'],rows[-1]['date'])
    d=enrich(official.build_result('2330.TW',rows,{'kind':'STOCK'},[]))
    assert d['ma20']==159.5 and d['ma60']==139.5 and d['swing']['matched']
    assert not d['income']['matched'] and d['yield'] is None

def test_scan_profile_never_backfills(monkeypatch):
    monkeypatch.setattr(official,'snapshot',lambda m:{'2412':{'date':'2026-11-05','close':130,'name':'中華電'}})
    monkeypatch.setattr(official,'catalog',lambda m:{})
    network=Mock(side_effect=AssertionError('scan must not download months'));monkeypatch.setattr(official,'month',network)
    token=official.history_months.set(0)
    try: d=official.fetch('2412.TW')
    finally: official.history_months.reset(token)
    assert d['price']==130 and network.call_count==0

def test_legacy_yahoo_cache_not_used_for_taiwan(monkeypatch):
    from app.services import research
    import time
    put('quote:2330.TW',{'cached_at':time.time(),'price':1,'source':'Yahoo Finance / yfinance'})
    fail=Mock(side_effect=RuntimeError('official unavailable'));monkeypatch.setattr(research,'fetch',fail)
    with pytest.raises(RuntimeError): research.research('2330')
    assert fail.call_count==1

def test_wrong_month_rejected(monkeypatch):
    monkeypatch.setattr(official,'_request',lambda *a,**k:{'fields':['日期','成交股數','收盤價'],'data':[['115/09/01','1','100']]})
    with pytest.raises(ValueError): official.month('2330','TW',date(2026,10,1),date(2026,11,6))



def test_tpex_snapshot_size_cap_fits_the_whole_market_file(monkeypatch):
    seen=[]
    import app.providers.bounded_http as bounded
    monkeypatch.setattr(bounded,'fetch_json',lambda url,params=None,**k:seen.append((url,k['max_bytes'])) or [])
    official._last_request.clear()
    official._request('https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes')
    official._request('https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL')
    # TPEx file was ~5.4 MB on 2026-12-17; 1 MiB dropped 164 OTC stocks.
    assert seen[0][1] >= 6*1024*1024 and seen[1][1] == 1024*1024


def test_background_snapshot_refetches_a_cut_short_cached_file(monkeypatch):
    import time
    from app.db import put
    put('official:snapshot:TWO',{'at':time.time(),'data':{'6488':{'date':'2026-11-05','close':500.0},
                                                          '_meta':{'complete':False}}})
    calls=[]
    def request(*a,**k):
        calls.append(k)
        return {'records':[{'Date':'1151105','SecuritiesCompanyCode':'7402','CompanyName':'x','Close':'68'}],'complete':True}
    monkeypatch.setattr(official,'_request',request)
    monkeypatch.setattr(official,'needs_evening_refresh',lambda *a:False)
    assert '6488' in official.snapshot('TWO')            # interactive: cached copy is fine
    assert calls==[]
    assert '7402' in official.snapshot('TWO',background=True)   # background: fetch again
    assert len(calls)==1


def test_empty_month_reason_tells_no_data_no_trade_and_broken_apart():
    detail=official.parse_month_detail
    assert detail({'stat':'很抱歉，沒有符合條件的資料!'},'TW')==([],'source_no_data')
    assert detail({'fields':['日期','成交股數','收盤價'],'data':[['115/10/01','0','--'],['115/10/02','0','--']]},'TW')==([],'no_trade')
    assert detail({'tables':[{'fields':['日 期','成交仟股','收盤'],'data':[]}]},'TWO')==([],'empty_table')
    with pytest.raises(ValueError):   # Traded but unreadable is a source problem, never "empty".
        detail({'fields':['日期','成交股數','收盤價'],'data':[['115/10/01','5,000','abc']]},'TW')
    rows,reason=detail({'fields':['日期','成交股數','收盤價'],'data':[['115/10/01','1,000','10.00'],['115/10/02','0','--']]},'TW')
    assert len(rows)==1 and reason is None


def test_four_mode_gap_names_why_every_month_is_empty(monkeypatch):
    from datetime import date
    from app.db import put
    from app.day_trader import reporting
    from jobs.refresh_history import months
    day=date(2026,12,14)
    keys=[f'official:month:TW:1213:{first:%Y%m}' for first in months(day)]
    for key in keys:put(key,{'at':1,'data':[]})
    data={'symbol':'1213.TW','price':10.0}
    assert reporting._repair_month_history(data,'2026-12-14')[1]=='all_cached_months_empty'  # No reasons yet.
    for first in months(day):put(official.empty_month_key('TW','1213',first),{'reason':'source_no_data'})
    assert reporting._repair_month_history(data,'2026-12-14')[1]=='months_source_no_data'
    for first in months(day):put(official.empty_month_key('TW','1213',first),{'reason':'no_trade'})
    assert reporting._repair_month_history(data,'2026-12-14')[1]=='months_no_trade'


def test_month_fetch_stores_the_empty_reason(monkeypatch):
    from datetime import date
    from app.db import get
    monkeypatch.setattr(official,'_request',lambda *a,**k:{'stat':'很抱歉，沒有符合條件的資料!'})
    first=date(2026,11,1)
    assert official.month('1213','TW',first,date(2026,12,14))==[]
    assert get(official.empty_month_key('TW','1213',first))['reason']=='source_no_data'


def test_rows_under_an_unknown_volume_column_are_a_format_problem_not_an_empty_month():
    with pytest.raises(ValueError):
        official.parse_month_detail({'fields':['日期','成交量(張)','收盤價'],'data':[['115/10/01','5','10.00']]},'TW')
    assert official.parse_month_detail({'fields':['日期','成交量(張)','收盤價'],'data':[]},'TW')==([],'empty_table')


def test_interactive_quote_keeps_working_when_one_month_is_unreadable(monkeypatch):
    """Codex P2: a traded-but-unreadable month now raises instead of looking empty. The quote
    still shows (older months past such a gap cannot feed moving averages anyway) and says so."""
    monkeypatch.setattr(official,'snapshot',lambda m:{'2412':{'date':'2026-11-05','close':130,'name':'中華電'}})
    monkeypatch.setattr(official,'catalog',lambda m:{'2412':{'kind':'STOCK','name':'中華電'}})
    monkeypatch.setattr(official,'_request',lambda *a,**k:{'fields':['日期','成交股數','收盤價'],
                                                            'data':[['115/11/03','5,000','abc']]})
    d=official.fetch('2412.TW')
    assert d['price']==130 and d['ma20'] is None
    assert any('部分歷史月份暫不可用' in w for w in d['warnings'])


def test_tpex_month_in_lots_parses_2026_12_format():
    # Shape of TPEx tradingStock on 2026-12-29: volume column became 成交張數 (lots).
    payload={'code':'6488','stat':'ok','tables':[{'fields':['日 期','成交張數','成交仟元','開盤','最高','最低','收盤','漲跌','筆數'],
             'data':[['115/11/02','10,402','7,831,069','740.00','770.00','731.00','760.00','4.00','22,796']]}]}
    rows,reason=official.parse_month_detail(payload,'TWO')
    assert reason is None and rows==[{'date':'2026-11-02','close':760.0,'volume':10402000}]
    fx={**payload,'code':'00953K'}
    assert official.parse_month_detail(fx,'TWO')[0][0]['volume']==1040200
