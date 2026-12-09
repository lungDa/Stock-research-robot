"""Regression checks for financial worker progress and durable snapshots."""
import time
from unittest.mock import Mock

from app.db import get, put
from app.providers.annual_free import TW_DATASETS
from app.providers.fundamentals import merge
from jobs import refresh_annual as annual, refresh_tw_financials as official
from tests.test_mopsfin import seed_metadata
from app.services.freshness import local_now


def test_cooling_annual_tasks_batched_and_checkpointed(monkeypatch):
    monkeypatch.setenv('FINMIND_TOKEN', 'test')
    symbols=[f'{code}.TW' for code in range(2000,2020)]
    for symbol in symbols:
        for feed in TW_DATASETS:
            put(f'annual:feed:{symbol}:{feed}', {
                'next_attempt':time.time()+3600, 'eps_schema':1,
                'schema':annual.TW_CASH_SCHEMA, 'period_schema':1})
    monkeypatch.setattr(annual, 'fetch_json', Mock(side_effect=AssertionError('no requests')))
    read=Mock(wraps=annual.get_many)
    write=Mock(wraps=annual.put)
    monkeypatch.setattr(annual,'get_many',read)
    monkeypatch.setattr(annual,'put',write)
    outcome=annual.run(symbols,max_requests=2)
    assert outcome['scanned_tasks']==len(symbols)*len(TW_DATASETS)
    assert outcome['annual_requests']==0
    assert read.call_count <= 8
    assert sum(call.args[0]=='annual:cursor' for call in write.call_args_list)==1


def test_completed_feed_and_snapshot_survive_following_interruption(monkeypatch):
    monkeypatch.setenv('FINMIND_TOKEN','test')
    symbol='2330.TW'
    today=local_now().date()
    year=today.year-1
    # First (EPS) feed succeeds, subsequent request simulates a killed worker.
    body={'status':200,'data':[{'stock_id':'2330','date':f'{year}-12-31','type':'EPS','value':3}]}
    monkeypatch.setattr(annual,'fetch_json',Mock(side_effect=[body,KeyboardInterrupt]))
    import pytest
    with pytest.raises(KeyboardInterrupt):
        annual.run([symbol],max_requests=2)
    assert get('annual:feed:'+symbol+':'+TW_DATASETS[0])['records']
    assert get('annual:shared:'+symbol) is not None


def test_eps_without_valid_value_not_counted_as_financial_update():
    row={'出表日期':str(local_now().date()),'公司代號':'6488','公司名稱':'環球晶',
         '年度':str(local_now().year-1911),'季別':'3','基本每股盈餘（元）':'--'}
    assert merge('TWO',[row],'eps','https://example.test',time.time())==0
    assert 'eps' not in get('fundamentals:index:TWO')['6488']['fields']


def test_official_cursor_advances_past_cooling_prefix(monkeypatch):
    seed_metadata()
    symbols=['6488.TWO','6500.TWO','6501.TWO']
    put('mopsfin:feed:6488.TWO:eps',{'next_attempt':time.time()+3600})
    put('mopsfin:feed:6500.TWO:eps',{'next_attempt':time.time()+3600})
    # Exhaust time after checking the first two cooling tasks. The next run
    # must not start at that same prefix.
    from types import SimpleNamespace
    ticks=[0]
    monkeypatch.setattr(official,'time',SimpleNamespace(time=time.time,monotonic=lambda:ticks[0]))
    real=official.get_many
    def get_many(keys):
        data=real(keys)
        if keys and keys[0].startswith('mopsfin:feed:'):
            class State(dict):
                def get(self,key,default=None):
                    if key=='next_attempt':ticks[0]+=13
                    return super().get(key,default)
            data={key:State(value) for key,value in data.items()}
        return data
    monkeypatch.setattr(official,'get_many',get_many)
    monkeypatch.setattr(official,'request',Mock(side_effect=AssertionError('no requests')))
    outcome=official.run(symbols)
    assert outcome['scanned_tasks']==2
    assert get('mopsfin:cursor')['value']==2


def test_q4_merge_preserves_other_fields_and_batches_history(monkeypatch):
    from app.providers import fundamentals
    current=local_now().date()
    year=current.year-1
    key='eps:official:6488.TWO'
    prior={'rows':{str(year):{'roe_pct':12,'field_sources':{'roe_pct':{'url':'old'}}}}}
    put(key,prior)
    rows=[{'出表日期':str(current),'公司代號':str(code),'公司名稱':'測試',
           '年度':str(year-1911),'季別':'4','基本每股盈餘（元）':'0'}
          for code in range(6488,6570)]
    read=Mock(wraps=fundamentals.get_many)
    monkeypatch.setattr(fundamentals,'get_many',read)
    assert fundamentals.merge('TWO',rows,'eps','https://example.test',time.time())==82
    stored=get(key)['rows'][str(year)]
    assert stored['eps']==0 and stored['roe_pct']==12
    assert stored['field_sources']['roe_pct']=={'url':'old'}
    assert read.call_count==2


def test_tpex_contract_failure_selects_documented_alternative_later(monkeypatch):
    from jobs import refresh_fundamentals as job
    from app.providers.fundamentals import OTC
    url=OTC+'mopsfin_t187ap06_O_ci'
    monkeypatch.setattr(job,'FEEDS',[('TWO','eps',url),('TW','eps','https://other.test')])
    current=local_now().date()
    row={'出表日期':str(current),'公司代號':'6488','公司名稱':'環球晶',
         '年度':str(current.year-1911),'季別':'3','基本每股盈餘（元）':'2.5'}
    def fetch(source,**kwargs):
        if source==url:raise ValueError('invalid contract')
        return {'records':[row],'complete':True}
    loader=Mock(side_effect=fetch)
    monkeypatch.setattr(job,'fetch_json',loader)
    job.run()
    assert loader.call_count==2
    key='fundamentals:feed:'+url
    state=get(key)
    assert state['source']==url+'A'
    put(key,{**state,'next_attempt':0})
    job.run()
    assert loader.call_count==3
    assert loader.call_args.args[0]==url+'A'
    assert get(key)['count']==1
    assert get('fundamentals:index:TWO')['6488']['fields']['eps']['source']==url+'A'


def test_tpex_failing_alternative_returns_to_documented_endpoint(monkeypatch):
    from jobs import refresh_fundamentals as job
    from app.providers.fundamentals import OTC
    url=OTC+'mopsfin_t187ap06_O_ci'
    monkeypatch.setattr(job,'FEEDS',[('TWO','eps',url),('TW','eps','https://other.test')])
    loader=Mock(side_effect=ValueError('沒有可解析的基本面資料'))
    monkeypatch.setattr(job,'fetch_json',loader)
    key='fundamentals:feed:'+url
    job.run()
    assert get(key)['source']==url+'A'
    put(key,{**get(key),'next_attempt':0})
    put('fundamentals:cursor',{'value':0})
    job.run()
    tpex=lambda:[c.args[0] for c in loader.call_args_list if c.args[0].startswith(url)]
    assert tpex()==[url,url+'A']
    assert 'source' not in get(key)
    put(key,{**get(key),'next_attempt':0})
    put('fundamentals:cursor',{'value':0})
    job.run()
    assert tpex()==[url,url+'A',url]


def test_unparsed_fundamentals_reason_is_specific():
    from app.providers.source_errors import describe
    detail=describe(ValueError('沒有可解析的基本面資料'),'共享基本面')
    assert detail['error_code']=='contract'
    assert '欄位' in detail['reason']
