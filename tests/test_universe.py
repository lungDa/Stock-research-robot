from pathlib import Path
from unittest.mock import Mock
import pytest
from app.db import get,put
import jobs.refresh_universe as job

def test_universe_refresh_from_small_snapshot(monkeypatch,tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(job,'snapshot',lambda market, **kw:{'2330':{'name':'台積電'},'00679B':{'name':'ETF'},'123456':{'name':'權證'},'_meta':{'complete':True}})
    job.build()
    text=Path('data/universe.csv').read_text()
    assert '2330.TW' in text and '00679B.TWO' in text and '123456' not in text

def test_empty_source_preserves_original(monkeypatch,tmp_path):
    monkeypatch.chdir(tmp_path);Path('data').mkdir();f=Path('data/universe.csv');f.write_text('original')
    monkeypatch.setattr(job,'snapshot',Mock(side_effect=RuntimeError('offline')))
    with pytest.raises(RuntimeError): job.build()
    assert f.read_text()=='original'

def test_weekly_master_reuses_database_cache(monkeypatch,tmp_path):
    monkeypatch.chdir(tmp_path)
    loader=Mock(return_value={'2330':{'name':'台積電'},'_meta':{'complete':True}})
    monkeypatch.setattr(job,'snapshot',loader)
    job.build();job.build()
    assert loader.call_count==2  # 上市、上櫃各一次，不是每次建立各打一遍

def test_partial_snapshot_is_disclosed(monkeypatch,tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(job,'snapshot',lambda market, **kw:{'00411A':{'name':'主動ETF'},'_meta':{'complete':False}})
    job.build()
    assert get('universe:scope')['partial'] is True
    assert '00411A.TWO' in Path('data/universe.csv').read_text()


def test_universe_asks_for_the_patient_background_snapshot(monkeypatch,tmp_path):
    monkeypatch.chdir(tmp_path)
    seen=[]
    monkeypatch.setattr(job,'snapshot',lambda market, **kw: seen.append((market,kw)) or {'2330':{'name':'台積電'},'_meta':{'complete':True}})
    job.build()
    assert seen and all(kw=={'background':True} for _,kw in seen)


def test_universe_records_fallback_health(monkeypatch,tmp_path):
    from app.db import get, put
    monkeypatch.chdir(tmp_path)
    put('universe:small:TWO',{'at':0,'rows':[{'symbol':'6488.TWO','name':'環球晶'}],'complete':True})
    put('universe:small:TW',{'at':0,'rows':[{'symbol':'2330.TW','name':'台積電'}],'complete':True})
    def snap(market, **kw):
        if market=='TWO': raise TimeoutError()
        return {'2330':{'name':'台積電'},'_meta':{'complete':True}}
    monkeypatch.setattr(job,'snapshot',snap)
    job.build()
    assert get('source_health:universe:TWO')['last_error']=='TimeoutError'
    assert get('source_health:universe:TW')['last_ok_at']


def test_registry_check_lists_differences_against_the_validated_registry():
    current={'TW':{'2330','1101','0050','9999'},'TWO':{'6488'}}
    registries={'TW':({'2330':{},'1101':{},'2317':{}},None),'TWO':({},None)}
    tw=job.registry_check(current,registries,None)['TW']
    assert tw['universe']==4 and tw['stocks']==3 and tw['registry']==3
    assert tw['not_in_registry_codes']==['9999']                   # 0050 is a fund
    assert tw['missing_codes']==['2317'] and 'added' not in tw
    assert 'not_in_registry' not in job.registry_check(current,registries,None)['TWO']


def test_same_day_reruns_keep_comparing_with_the_previous_day():
    day1={'TW':{'2330','1101'},'TWO':{'6488'}}
    _,doc=job.record_check(day1,{},None,'2027-01-04')
    day2={'TW':{'2330','2317'}}                                     # TWO unavailable today
    first,doc=job.record_check(day2,{},doc,'2027-01-05')
    assert first['TW']['added_codes']==['2317'] and first['TW']['removed_codes']==['1101']
    again,doc=job.record_check(day2,{},doc,'2027-01-05')
    assert again['TW']['added_codes']==['2317']                     # rerun: still against 01-04
    assert doc['symbols']['TWO']==['6488'] and 'TWO' not in again   # kept, not reported empty
    bad,_=job.record_check({'TW':{'2330'}},{},{'date':'x','symbols':{'TW':['<script>','2330']}},'2027-01-06')
    assert bad['TW']['removed']==0


def test_build_prints_and_stores_the_registry_check(monkeypatch,tmp_path,capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(job,'snapshot',lambda market, **kw:{'2330':{'name':'台積電'},'_meta':{'complete':True}})
    out=job.build()
    assert out['registry_check']['TW']['stocks']==1 and out['registry_check']['TW']['registry']==0
    assert get('universe:registry_check')['symbols']['TW']==['2330'] and get('universe:scope')['count']
    assert 'UNIVERSE_CHECK {' in capsys.readouterr().out
    monkeypatch.setattr(job,'put_many',Mock(side_effect=RuntimeError('db')))
    out=job.build()
    assert out['registry_check'] is None and get('universe:scope')['count']
    assert 'UNIVERSE_CHECK {"error": "RuntimeError"}' in capsys.readouterr().out
