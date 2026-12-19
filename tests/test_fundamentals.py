import time
import pytest
from datetime import date,timedelta
from app.db import get,put
from app.providers.fundamentals import parse,merge,attach,FEEDS
from jobs import refresh_fundamentals as job

TODAY=date.today().isoformat()

def row(**kw): return {'出表日期':TODAY,'公司代號':'2330','公司名稱':'台積電',**kw}
def base():
    return {'symbol':'2330.TW','kind':'UNKNOWN','eps':None,'roe':None,'pe':None,'yield':None,'warnings':[]}

def test_fund_classification_requires_explicit_type():
    d={'出表日期':TODAY,'基金代號':'0050','基金類型':'國內成分證券指數股票型基金'}
    assert parse(d,'TW','fund','https://x',0)[1]['fields']['kind']['value']=='ETF'
    d['基金類型']='國內成分證券交易所交易基金'
    assert parse(d,'TW','fund','https://x',0)[1]['fields']['kind']['value']=='ETF'
    d['基金類型']='指數投資證券ETN'
    assert 'kind' not in parse(d,'TW','fund','https://x',0)[1]['fields']

def test_roc_ytd_eps_and_missing():
    p=parse(row(年度='115',季別='3',**{'基本每股盈餘（元）':'-1.20'}),'TW','eps','https://x',0)
    assert p[1]['fields']['eps']['period']=='2026Q3'
    assert p[1]['fields']['eps']['value']==-1.2
    assert 'eps' not in parse(row(年度='115',季別='3'),'TW','eps','https://x',0)[1]['fields']

def test_invalid_quarter_code_date_rejected():
    assert parse(row(年度='115',季別='9'),'TW','eps','https://x',0) is None
    assert parse(row(公司代號='2330A'),'TW','valuation','https://x',0) is None
    assert parse(row(出表日期='bad'),'TW','valuation','https://x',0) is None

def test_tpex_fields_zero_yield_not_ttm():
    r={'Date':TODAY,'SecuritiesCompanyCode':'6488','CompanyName':'環球晶','PriceEarningRatio':'20.5','YieldRatio':'0'}
    merge('TWO',[r],'valuation','https://x',time.time())
    d=attach({**base(),'symbol':'6488.TWO'})
    assert d['kind']=='STOCK' and d['pe']==20.5
    assert d['yield'] is None
    assert d['fundamental_details']['official_yield']['value']==0

def test_roe_report_not_eligible():
    merge('TW',[row(**{'股東權益報酬率(%)':'30'})],'roe_report','https://x',0)
    d=attach(base())
    assert d['roe'] is None
    assert d['fundamental_details']['reported_roe']['value']==.3

def test_old_period_cannot_replace_newer_eps():
    for quarter,value in [('3','20'),('2','10')]:
        merge('TW',[row(年度='115',季別=quarter,**{'基本每股盈餘（元）':value})],'eps','https://x',0)
    assert attach(base())['eps']==20

def test_expired_valuation_does_not_reuse_quote_value():
    old=(date.today()-timedelta(days=15)).isoformat()
    merge('TW',[row(出表日期=old,PEratio='22')],'valuation','https://x',0)
    assert attach({**base(),'pe':12})['pe'] is None

def test_missing_warning_deduplicated():
    d=attach(attach(base()))
    assert sum(x.startswith('基本面尚缺：') for x in d['warnings'])==1

def test_worker_two_requests_cooldown_and_partial_merge(monkeypatch):
    calls=[]
    monkeypatch.setattr(job,'FEEDS',[('TW','eps','https://1'),('TWO','eps','https://2')])
    def fetch(url,**kwargs):
        calls.append(kwargs)
        return {'records':[row(年度='115',季別='3',**{'基本每股盈餘（元）':'4'})],'complete':False}
    monkeypatch.setattr(job,'fetch_json',fetch)
    job.run();job.run()
    assert len(calls)==2
    assert all(c['max_bytes']==1048576 and c['array'] for c in calls)
    # TW keeps the short budget; TPEx gets the patient background budget.
    assert (calls[0]['seconds'],calls[0]['socket_timeout'])==(6,(2,2))
    assert (calls[1]['seconds'],calls[1]['socket_timeout'])==(20,(5,15))
    assert get('fundamentals:feed:https://1')['complete'] is False
    assert attach(base())['eps']==4

def test_worker_failure_keeps_data_and_rotates(monkeypatch):
    merge('TW',[row(PEratio='20')],'valuation','https://x',0)
    monkeypatch.setattr(job,'fetch_json',lambda *a,**k: (_ for _ in ()).throw(TimeoutError()))
    results=job.run()
    assert len(results)==2
    assert get('fundamentals:cursor')['value']==2
    assert attach(base())['pe']==20


def test_timeout_retries_earlier_without_erasing_last_success(monkeypatch):
    import requests
    from app.db import get, put

    now = 10000
    key = 'fundamentals:feed:https://one'
    monkeypatch.setattr(job, 'FEEDS', [('TW', 'eps', 'https://one'), ('TWO', 'eps', 'https://two')])
    monkeypatch.setattr(job.time, 'time', lambda: now)

    def timeout(*args, **kwargs):
        raise requests.ReadTimeout('source unavailable')

    monkeypatch.setattr(job, 'fetch_json', timeout)
    put(key, {'updated_at': 2000, 'count': 100, 'complete': True})
    assert job._run()[0]['status'] == 'failed:ReadTimeout'
    assert get(key) == {'updated_at': 2000, 'count': 100, 'complete': True, 'attempts': [now],
                        'next_attempt': now + 3600, 'retry': True, 'failed_at': now}



def _feeds(monkeypatch, n=5):
    feeds=[('TW','eps',f'https://f{i}') for i in range(n)]
    monkeypatch.setattr(job,'FEEDS',feeds)
    return feeds


def test_due_temporary_failure_is_retried_before_the_rotation_comes_back(monkeypatch):
    import requests
    _feeds(monkeypatch,6)
    clock={'now':100000}
    monkeypatch.setattr(job.time,'time',lambda: clock['now'])
    calls=[]; f0=[]
    def fetch(url,**kw):
        calls.append(url)
        if url=='https://f0' and not f0:
            f0.append(1)
            raise requests.ReadTimeout('slow')
        return {'records':[row(年度='115',季別='3',**{'基本每股盈餘（元）':'4'})],'complete':True}
    monkeypatch.setattr(job,'fetch_json',fetch)
    job._run()                                  # f0 times out, f1 ok; cursor -> 2
    assert calls==['https://f0','https://f1'] and get('fundamentals:cursor')['value']==2
    clock['now']+=1800; calls.clear(); job._run()  # not due yet: normal rotation f2, f3
    assert calls==['https://f2','https://f3']
    clock['now']+=1900; calls.clear(); out=job._run()  # due: f0 first, then one rotation step f4
    assert calls==['https://f0','https://f4'] and out[0].get('retry') and get('fundamentals:cursor')['value']==5
    assert 'retry' not in get('fundamentals:feed:https://f0')


def test_rolling_cap_of_three_attempts_per_day(monkeypatch):
    import requests
    _feeds(monkeypatch,3)
    clock={'now':100000}
    monkeypatch.setattr(job.time,'time',lambda: clock['now'])
    hits=[]
    def fetch(url,**kw):
        hits.append(url)
        raise requests.ConnectionError('down') if url=='https://f0' else requests.HTTPError(response=type('R',(),{'status_code':404})())
    monkeypatch.setattr(job,'fetch_json',fetch)
    for _ in range(8):
        job._run(); clock['now']+=3700
    assert hits.count('https://f0')==3
    state=get('fundamentals:feed:https://f0')
    assert 'retry' not in state and state['next_attempt']>=min(state['attempts'])+86400


def test_429_waits_two_hours_and_cut_stream_is_retried(monkeypatch):
    import requests
    _feeds(monkeypatch,2)
    monkeypatch.setattr(job.time,'time',lambda: 1000)
    seq=iter([requests.HTTPError(response=type('R',(),{'status_code':429})()),
              {'records':[row(年度='115',季別='3',**{'基本每股盈餘（元）':'4'})],'complete':False,'reason':'時間預算'}])
    def fetch(url,**kw):
        v=next(seq)
        if isinstance(v,Exception): raise v
        return v
    monkeypatch.setattr(job,'fetch_json',fetch)
    job._run()
    assert get('fundamentals:feed:https://f0')['next_attempt']==1000+7200
    one=get('fundamentals:feed:https://f1')
    assert one['next_attempt']==1000+3600 and one['retry'] and 'complete_at' not in one


def test_records_source_health(monkeypatch):
    import requests
    from app.services import source_health
    _feeds(monkeypatch,2)
    def fetch(url,**kw):
        if url=='https://f0': raise requests.ReadTimeout('x')
        return {'records':[row(年度='115',季別='3',**{'基本每股盈餘（元）':'4'})],'complete':True}
    monkeypatch.setattr(job,'fetch_json',fetch)
    job._run()
    assert get('source_health:fundamentals:f0')['last_error']=='ReadTimeout'
    assert get('source_health:fundamentals:f1')['consecutive_failures']==0



def test_cap_holds_even_after_an_attempt_was_cut_off(monkeypatch):
    _feeds(monkeypatch,2)
    now=500000
    monkeypatch.setattr(job.time,'time',lambda: now)
    put('fundamentals:feed:https://f0',{'attempts':[now-3000,now-2000,now-1000],'next_attempt':now-1})
    monkeypatch.setattr(job,'fetch_json',lambda url,**kw: pytest.fail('cap reached') if url=='https://f0'
                        else {'records':[row(年度='115',季別='3',**{'基本每股盈餘（元）':'4'})],'complete':True})
    out=job._run()
    assert out[0]['status'].startswith('cached') and get('fundamentals:feed:https://f0')['next_attempt']==now-3000+86400


def test_cut_stream_with_no_complete_company_is_still_retried(monkeypatch):
    _feeds(monkeypatch,2)
    monkeypatch.setattr(job.time,'time',lambda: 1000)
    monkeypatch.setattr(job,'fetch_json',lambda url,**kw: {'records':[{'x':1}],'complete':False,'reason':'時間預算'})
    job._run()
    st=get('fundamentals:feed:https://f0')
    assert st['retry'] and st['next_attempt']==1000+3600


def test_official_empty_sector_counts_as_complete(monkeypatch):
    from app.providers.fundamentals import OTC
    url=OTC+'mopsfin_t187ap06_O_basi'
    monkeypatch.setattr(job,'FEEDS',[('TWO','eps',url),('TW','eps','https://f1')])
    monkeypatch.setattr(job.time,'time',lambda: 7000)
    empty={'Date':TODAY,'SecuritiesCompanyCode':'','CompanyName':'','Year':'','Season':'','基本每股盈餘（元）':''}
    monkeypatch.setattr(job,'fetch_json',lambda u,**kw: {'records':[empty],'complete':True} if u==url
                        else {'records':[row(年度='115',季別='3',**{'基本每股盈餘（元）':'4'})],'complete':True})
    job._run()
    assert get('fundamentals:feed:'+url)['complete_at']==7000


def test_tpex_request_starts_only_when_its_worst_case_fits(monkeypatch):
    monkeypatch.setattr(job,'FEEDS',[('TW','eps','https://f0'),('TWO','eps','https://f1')])
    monkeypatch.setattr(job,'RUN_BUDGET',30)  # TW needs 10 s, TPEx's worst case is 35 s
    calls=[]
    monkeypatch.setattr(job,'fetch_json',lambda u,**kw: calls.append(u) or
                        {'records':[row(年度='115',季別='3',**{'基本每股盈餘（元）':'4'})],'complete':True})
    job._run()
    assert calls==['https://f0']


def test_a_trickling_download_is_abandoned_and_nothing_else_starts(monkeypatch):
    import threading
    monkeypatch.setattr(job,'FEEDS',[('TW','eps','https://f0'),('TW','eps','https://f1')])
    monkeypatch.setattr(job,'_budget',lambda market,url='': (6,(2,2),0.2))
    release=threading.Event(); calls=[]
    def fetch(u,**kw):
        calls.append(u); release.wait(5)
        return {'records':[],'complete':True}
    monkeypatch.setattr(job,'fetch_json',fetch)
    out=job._run()
    release.set()
    assert calls==['https://f0'] and out[0]['status']=='failed:HardTimeout'
    assert get('fundamentals:feed:https://f0')['retry'] and get('fundamentals:cursor')['value']==1


def test_large_reports_get_a_bigger_cap_and_budget():
    from app.providers.fundamentals import OTC, TW
    assert job.max_bytes(TW+'opendata/t187ap06_L_ci')==3145728 and job.max_bytes(TW+'opendata/t187ap29_C_L')==3145728
    assert job._budget('TW',TW+'opendata/t187ap29_C_L')==(12,(3,5),17)
    assert job._budget('TW',TW+'opendata/t187ap47_L')==(6,(2,2),10)
