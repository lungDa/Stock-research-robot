from datetime import date
import uuid
import pytest
from app.providers.taiwan_official import parse_dated_tw_snapshot
from app.db import get
from jobs import recommend

DAY=date(2026,11,27)
def report():
    return {'stat':'OK','date':'20261127','tables':[{'title':'115年11月27日 每日收盤行情(全部)',
        'fields':['證券代號','證券名稱','收盤價'],'data':[['2330','台積電','1,500'],['2412','中華電','--']]}]}

def test_dated_report_requires_matching_dates_and_columns():
    result=parse_dated_tw_snapshot(report(),DAY)
    assert result['2330']['close']==1500 and result['2330']['date']==str(DAY)
    assert '2412' not in result
    assert not result['_meta']['complete']
    with pytest.raises(ValueError):parse_dated_tw_snapshot(report(),date(2026,11,26))
    data=report();data['tables'][0]['title']='115年11月26日 每日收盤行情'
    with pytest.raises(ValueError):parse_dated_tw_snapshot(data,DAY)

def test_ranking_reads_verified_fallback(monkeypatch):
    from app.providers import taiwan_official as p
    def fail(market,**options):
        raise TimeoutError()
    monkeypatch.setattr(p,'snapshot',fail)
    monkeypatch.setattr(p,'dated_tw_snapshot',lambda day:parse_dated_tw_snapshot(report(),day))
    rows=recommend.ranking_snapshots(DAY)
    assert rows['TW']['2330']['date']==str(DAY)
    # No TWO rows; only in-memory diagnostics remain.
    assert set(rows['TWO'])=={'_meta'} and rows['TWO']['_meta']['diagnostics']['snapshot_error']=='TimeoutError'
    stored=get('recommendations:prices:TW:'+str(DAY))
    assert 'diagnostics' not in stored['_meta']
    assert {k:v for k,v in rows['TW'].items() if k!='_meta'}=={k:v for k,v in stored.items() if k!='_meta'}

def test_login_alert_uses_uuid(monkeypatch):
    from app.day_trader import admin_bootstrap,login_alerts
    from app.channels import line
    monkeypatch.setattr(admin_bootstrap,'admin_identity_matches',lambda user:True)
    keys=[]
    monkeypatch.setattr(line,'push',lambda user,text,key:keys.append(key))
    assert login_alerts.notify_admin_login('Utest','session')
    assert str(uuid.UUID(keys[0]))==keys[0]
