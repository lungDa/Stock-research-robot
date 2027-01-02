import copy,time
from datetime import date,datetime,timedelta
import pytest
from app.db import get,put
from app.services import market_recommendations as m
from app.services.multifactor import DEFAULT,rule
from app.services.freshness import TAIPEI

DAY=date(2026,11,10)
pytestmark=pytest.mark.usefixtures('taiwan_market')

@pytest.fixture(autouse=True)
def morning_clock(taiwan_market,monkeypatch):
    monkeypatch.setattr('app.services.freshness.local_now',lambda:datetime(2026,11,10,11,30,tzinfo=TAIPEI))
def config():
    c=copy.deepcopy(DEFAULT);c['stock_rules']=[rule('eps_latest',1,1)];return c

def item(symbol='2412.TW',eps=2):
    return ({'symbol':symbol,'name':symbol,'kind':'STOCK','price':100,'date':'2026-11-09','data_status':'partial','currency':'TWD'}, {'2025':{'eps':eps}})

def test_strict_matches_are_not_padded_with_relaxed_candidates():
    c=config()
    items=[item(f'{1000+i}.TW', 1.2 if i<3 else .85) for i in range(12)]
    r=m.rank(items,c,DAY)
    assert len(r['items'])==3 and r['matched']==3 and r['round']==0
    assert all(d['relaxation_round']==0 for d in r['items'])
    assert {d['symbol'] for d in r['items']}=={'1000.TW','1001.TW','1002.TW'}


def test_only_relax_when_zero_and_never_mutate():
    c=config();old=copy.deepcopy(c)
    r=m.rank([item(eps=1.01),item('2330.TW',.95)],c,DAY)
    assert r['round']==0 and r['matched']==1
    assert r['items'][0]['symbol']=='2412.TW'
    r=m.rank([item(eps=.95)],c,DAY)
    assert r['round']==1 and r['matched']==1 and r['items'][0]['relaxation_round']==1
    assert c==old


def test_first_successful_relaxed_round_is_not_padded():
    r=m.rank([item(eps=.95),item('2330.TW',.85)],config(),DAY)
    assert r['round']==1 and r['matched']==1
    assert [d['symbol'] for d in r['items']]==['2412.TW']
    assert r['rules'][0]['threshold']==.9


def test_later_relaxed_round_scans_all_candidates_before_top_ten():
    items=[item(f'{n:04}.TW',eps=.85) for n in range(1031,1010,-1)]
    r=m.rank(items,config(),DAY)
    assert r['round']==2 and r['matched']==21 and len(r['items'])==10
    assert r['items'][0]['symbol']=='1011.TW'
    assert all(d['relaxation_round']==2 for d in r['items'])


@pytest.mark.parametrize('eps,round_',[(2,0),(.95,1),(.7,3)])
def test_summary_describes_zero_match_relaxation(eps,round_):
    report={**m.rank([item(eps=eps)],config(),DAY),
            'coverage':{'universe':1,'stock_quotes':1},'slot_label':'11:30',
            'target_date':'2026-11-09','universe_partial':False}
    text=m.messages(report)[0]
    assert report['round']==round_
    assert '為補足前10名' not in text
    assert ('放寬至第' in text)==bool(round_)
    assert '規則：' not in text and '非報酬預測' not in text
    if not report['items']:assert '目前無可推薦個股' in text

def test_three_rounds_no_padding_missing_and_boolean_guards():
    assert m.rank([item(eps=.7)],config(),DAY)['round']==3
    assert not m.rank([item(eps=.7)],config(),DAY)['items']
    c=config();c['missing_policy']='available'
    d,rows=item();rows['2025']['eps']=None
    r=m.rank([(d,rows)],c,DAY)
    assert r['round']==3 and not r['items'] and r['eligible']==0
    c['stock_rules'] += [rule('fcf_positive',1,1,'=='),rule('fcf_coverage',1,1,'>=')]
    assert m.relaxed(c,3)['stock_rules'][1:]==c['stock_rules'][1:]

def test_top_ten_deterministic_excludes_nonstocks():
    items=[item(f'{n:04}.TW') for n in range(31,10,-1)]
    d,rows=item('0050.TW');d['kind']='ETF';items.append((d,rows))
    r=m.rank(items,config(),DAY)
    assert len(r['items'])==10 and r['matched']==21
    assert r['items'][0]['symbol']=='0011.TW'

def test_calendar_holiday_and_previous_session(monkeypatch):
    monkeypatch.setattr(m,'calendar',lambda year:{'year':year,'closed':['2026-11-09'],'opened':[]})
    assert not m.is_session(date(2026,11,9))
    assert m.target_day(DAY,'morning')==date(2026,11,6)
    assert m.target_day(DAY,'evening')==DAY
    put('recommendations:session_overrides',{'2026-11-10':False})
    assert not m.is_session(DAY)

def test_calendar_contract(monkeypatch):
    from app.providers import bounded_http
    monkeypatch.setattr(m,'local_now',lambda:datetime(2026,11,10,tzinfo=TAIPEI))
    rows=[[f'2026-01-{d:02}','依規定放假',''] for d in range(1,6)]
    rows += [['2026-01-06','開始交易日','開始交易']]
    payload={'stat':'ok','date':'20260101','queryYear':2026,'title':'115 年市場開休市日期',
             'fields':['日期','名稱','說明'],'data':rows,'total':len(rows)}
    monkeypatch.setattr(bounded_http,'fetch_json',lambda *a,**kw:payload)
    assert m.calendar(2026)['opened']==['2026-01-06']
    with pytest.raises(ValueError,match='年度不符'):m.calendar(2024)

def test_collect_visits_beyond_thirty_and_personal_isolation():
    symbols=[f'{n:04}.TW' for n in range(1000,1041)]
    index={s[:4]:{'fields':{'kind':{'value':'STOCK'}}} for s in symbols}
    put('fundamentals:index:TW',index)
    snapshots={'TW':{s[:4]:{'date':'2026-11-09','close':100,'name':s} for s in symbols}}
    put('annual:Ualice:'+symbols[-1],{'2025':{'eps':9}})
    items,stats=m.collect(symbols,snapshots,date(2026,11,9),'Ualice',time.monotonic()+10)
    assert stats['stock_quotes']==41 and items[-1][1]['2025']['eps']==9
    bob,_=m.collect(symbols,snapshots,date(2026,11,9),'Ubob',time.monotonic()+10)
    assert not bob[-1][1]
    snapshots['TW'][symbols[0][:4]]['date']='2026-11-10'
    _,stats=m.collect(symbols,snapshots,date(2026,11,9),'Ualice',time.monotonic()+10)
    assert stats['stock_quotes']==40

def test_outbox_stable_retry_and_no_duplicate(monkeypatch):
    from jobs import recommend as j
    calls=[]
    def push(user,text,key):
        calls.append((user,text,key))
        if len(calls)==2:raise TimeoutError('uncertain')
    monkeypatch.setattr(j,'push',push)
    with pytest.raises(TimeoutError):j.deliver('Ualice','out',['summary','stock'],False,100)
    j.deliver('Ualice','out',['changed content'],False,100)
    assert calls[1]==calls[2] and len(calls)==3
    j.deliver('Ualice','out',[],False,100)
    assert len(calls)==3
    j.deliver('Ualice','preview',['x'],True,0);assert get('preview') is None

def test_quota_never_creates_outbox_when_insufficient():
    from jobs import recommend as j
    with pytest.raises(RuntimeError):j.deliver('Ualice','out',['x'],False,5)
    assert get('out') is None

def setup_job(monkeypatch):
    from jobs import recommend as j
    from app.providers import taiwan_official,universe
    from jobs import refresh_universe
    monkeypatch.setattr(j,'is_session',lambda day:True)
    monkeypatch.setattr(j,'local_now',lambda:datetime(2026,11,10,11,30,tzinfo=TAIPEI))
    monkeypatch.setattr(j,'member_users',lambda:['Ualice','Ubob'])
    monkeypatch.setattr(j,'can_use_personal',lambda u:True)
    m.enable('Ualice',True)
    monkeypatch.setattr(j,'target_day',lambda today,slot:date(2026,11,9) if slot=='morning' else today)
    monkeypatch.setattr(refresh_universe,'build',lambda:None)
    monkeypatch.setattr(universe,'load',lambda:['2412.TW','6488.TWO'])
    monkeypatch.setattr(taiwan_official,'dated_tw_snapshot',lambda day:{})
    monkeypatch.setattr(taiwan_official,'snapshot',lambda market,**k:{'2412' if market=='TW' else '6488':{'date':'2026-11-09','close':100,'name':'stock'},'_meta':{'complete':True}})
    monkeypatch.setattr(j,'collect',lambda *a:([item()],{'universe':2,'stock_quotes':2}))
    monkeypatch.setattr(j,'settings_for',lambda user:config())
    return j

def test_run_subscriber_slot_preview_no_push(monkeypatch):
    j=setup_job(monkeypatch)
    monkeypatch.setattr(j,'quota',lambda:pytest.fail('preview quota call'))
    monkeypatch.setattr(j,'push',lambda *a:pytest.fail('preview push'))
    r=j.run('morning',now=datetime(2026,11,10,11,30,tzinfo=TAIPEI))
    assert r['status']=='preview' and len(r['reports'])==1
    report=get('recommendations:preview:Ualice')
    assert report['target_date']=='2026-11-09' and not get('recommendations:latest:Ubob')
    assert len(m.messages(report))==2
    with pytest.raises(RuntimeError):j.run('evening',now=datetime(2026,11,10,19,30,tzinfo=TAIPEI))

def test_job_send_idempotent_and_outside_window(monkeypatch):
    j=setup_job(monkeypatch);calls=[]
    monkeypatch.setattr(j,'quota',lambda:100)
    monkeypatch.setattr(j,'push',lambda *a:calls.append(a))
    monkeypatch.setattr(j,'push_messages',lambda *a:calls.append(a))
    now=datetime(2026,11,10,11,30,tzinfo=TAIPEI)
    j.run('morning',False,now);j.run('morning',False,now)
    # Summary and the stock cards travel in ONE push (one retry key, one quota unit).
    assert len(calls)==1
    payload=calls[0][1]
    assert [m['type'] for m in payload]==['text','flex'] and '個人排名' in payload[0]['text']
    assert j.run('morning', False, now.replace(hour=13))['status'] == 'outside_send_window'
    assert len(calls) == 1


@pytest.mark.parametrize('main_sent',[False,True])
@pytest.mark.parametrize('four_pending',[False,True])
def test_four_report_recovers_independently_of_existing_main_outbox(monkeypatch,main_sent,four_pending):
    from app.day_trader import reporting
    j=setup_job(monkeypatch)
    now=datetime(2026,11,10,11,30,tzinfo=TAIPEI)
    main_key='recommendations:outbox:2026-11-10:morning:Ualice'
    four_key='four_rankings:outbox:2026-11-10:morning:Ualice'
    put(main_key,{'created_at':time.time(),'messages':[
        {'text':'saved main','retry_key':'main-retry','sent':main_sent}]})
    if four_pending:
        put(four_key,{'created_at':time.time(),'messages':[
            {'text':'saved four','retry_key':'four-retry','sent':False}]})
    monkeypatch.setattr(reporting,'preferences',lambda u:{'enabled':u=='Ualice'})
    refreshed=[]
    def refresh(user,day,**kwargs):
        refreshed.append((user,day))
        return {'as_of':day,'rankings':{'long_term':[{'symbol':'2330.TW'}]}}
    monkeypatch.setattr(reporting,'refresh_cached',refresh)
    monkeypatch.setattr(reporting,'summary',lambda report:'new four')
    monkeypatch.setattr(j,'four_payload',lambda report,summary:summary(report))
    monkeypatch.setattr(j,'collect',lambda *a:pytest.fail('must resume the saved main report'))
    monkeypatch.setattr(j,'quota',lambda:100)
    calls=[]
    monkeypatch.setattr(j,'push',lambda *a:calls.append(a))
    j.run('morning',False,now)
    j.run('morning',False,now)
    four_text='saved four' if four_pending else 'new four'
    assert sum(call[1]==four_text for call in calls)==1
    assert sum(call[1]=='saved main' for call in calls)==(0 if main_sent else 1)
    if not main_sent:
        assert calls[0]==('Ualice','saved main','main-retry')  # Top 10 goes first.
    if four_pending:
        assert ('Ualice','saved four','four-retry') in calls
        assert refreshed==[]
    else:
        assert refreshed==[('Ualice','2026-11-09')]
    assert all(entry['sent'] for key in (main_key,four_key) for entry in get(key)['messages'])

def test_preferences_api_and_line_commands():
    from fastapi.testclient import TestClient
    from app.api.server import app
    from app.channels.commands import handle
    client=TestClient(app);headers={'Authorization':'Bearer '+'a'*24}
    assert client.get('/recommendations/preferences').status_code==401
    assert client.put('/recommendations/preferences',headers=headers,json={'enabled':True}).json()['enabled']
    assert not m.preferences('Ubob')['enabled']
    assert '關閉' in handle('Ualice','排名通知關閉')
    assert '開啟' in handle('Ualice','排名通知開啟')
    handle('Ualice','通知關閉');assert not m.preferences('Ualice')['enabled']

def test_deadline_stops_without_partial_market_result():
    with pytest.raises(TimeoutError):m.collect(['2412.TW'],{},DAY,'Ualice',time.monotonic()-1)

def test_required_missing_cannot_pass_even_when_other_rules_score_high():
    c=config();c['missing_policy']='available';c['stock_rules'].append(rule('roe_avg',15,1,weight=1))
    assert not m.rank([item()],c,DAY)['items']

def test_relax_upward_for_upper_bound_and_streak_rounding():
    c=config();c['stock_rules']=[rule('price_ma20',10,1,'<'),rule('dividend_streak',10,10,'>=')]
    r=m.relaxed(c,1)
    assert r['stock_rules'][0]['threshold']>10 and r['stock_rules'][1]['threshold']==9



def test_late_recommendation_skips_before_probe_or_delivery(monkeypatch):
    from datetime import datetime
    from jobs import recommend

    def unexpected(*args, **kwargs):
        raise AssertionError('a missed send window must not touch services')

    monkeypatch.setattr(recommend, 'init_db', unexpected)
    monkeypatch.setattr(recommend, 'push', unexpected)
    now = datetime(2026, 11, 24, 12, 30, tzinfo=recommend.TAIPEI)
    assert recommend.run('morning', dry_run=False, now=now)['status'] == 'outside_send_window'


def test_one_market_unavailable_is_explicitly_partial(monkeypatch):
    from app.providers import taiwan_official
    j=setup_job(monkeypatch)
    def snapshot(market, **k):
        if market=='TWO': raise TimeoutError('source unavailable')
        return {'2412':{'date':'2026-11-10','close':100,'name':'stock'},'_meta':{'complete':True}}
    monkeypatch.setattr(taiwan_official,'snapshot',snapshot)
    now=datetime(2026,11,10,19,30,tzinfo=TAIPEI)
    assert j.run('evening',now=now)['status']=='preview'
    report=get('recommendations:preview:Ualice')
    assert report['universe_partial'] and report['missing_markets']==['TWO']
    assert '未涵蓋市場：上櫃' in m.messages(report)[0]


def test_compact_text_ranking_keeps_order_date_scope_and_missing_data_without_rules_dump():
    items = [
        {'name': '測試甲', 'symbol': '2412.TW', 'date': '2026-11-09', 'price': 100,
         'relaxation_round': 1, 'rating': {'grade': '買', 'score': 80, 'coverage': 75,
             'checks': [{'label': '可選財報欄位', 'passed': None}]}},
        {'name': '測試乙', 'symbol': '2330.TW', 'date': '2026-11-09', 'price': 200,
         'relaxation_round': 1, 'rating': {'grade': '觀望', 'score': 70, 'coverage': 100,
             'checks': [{'label': '完整資料', 'passed': True}]}},
    ]
    report = {'items': items, 'round': 1, 'slot_label': '19:30', 'target_date': '2026-11-09',
              'eligible': 3, 'matched': 2, 'universe_partial': True, 'missing_markets': ['TWO'],
              'rules': [{'metric': 'eps_latest', 'threshold': 12345, 'enabled': True}]}
    heading, first, second = m.messages(report)
    assert len(heading) < 230 and '規則：' not in heading
    assert '收盤日 2026-11-09' in heading and '放寬至第 1 輪' in heading
    assert '未涵蓋市場：上櫃' in heading and '12345' not in heading
    assert first.startswith('第1名｜測試甲（2412.TW）') and '部分加分資料缺漏' in first
    assert second.startswith('第2名｜測試乙（2330.TW）') and '缺漏' not in second
    assert '非報酬' not in heading + first + second and '非即時' not in heading


def test_early_run_builds_first_and_holds_pushes_until_the_slot(monkeypatch):
    from app.day_trader import reporting
    j=setup_job(monkeypatch)
    clock={'now':datetime(2026,11,10,11,18,tzinfo=TAIPEI)}
    monkeypatch.setattr(j,'local_now',lambda:clock['now'])
    monkeypatch.setattr(reporting,'preferences',lambda u:{'enabled':u=='Ualice'})
    built=[]
    def refresh(user,day,**kwargs):
        built.append(clock['now'])
        return {'as_of':day,'rankings':{'long_term':[{'symbol':'2330.TW'}]}}
    monkeypatch.setattr(reporting,'refresh_cached',refresh)
    monkeypatch.setattr(reporting,'summary',lambda report:'four')
    monkeypatch.setattr(j,'four_payload',lambda report,summary:summary(report))
    monkeypatch.setattr(j,'quota',lambda:100)
    pushes=[]
    monkeypatch.setattr(j,'push',lambda *a:pushes.append((clock['now'],'text')))
    monkeypatch.setattr(j,'push_messages',lambda *a:pushes.append((clock['now'],'top10')))
    naps=[]
    def sleep(seconds):
        naps.append(seconds)
        clock['now']+=timedelta(seconds=seconds)
    # Without early, 11:18 is outside the window and nothing runs.
    assert j.run('morning',False,clock['now'],catch_up=True)['status']=='outside_send_window'
    r=j.run('morning',False,clock['now'],catch_up=True,early=True,sleep=sleep)
    assert r['status']=='sent' and r['top10_messages_accepted']==1 and r['four_rank_messages_accepted']==1
    slot=datetime(2026,11,10,11,30,tzinfo=TAIPEI)
    # Top 10 was built before the slot and held; four-mode is built only after Top 10 went out.
    assert built and built[0]>=slot
    assert [kind for _,kind in pushes]==['top10','text'] and all(t>=slot for t,_ in pushes)
    assert len(naps)==1  # One plain sleep: nothing touches the database while waiting.
    # Earlier than the lead: still outside the window.
    assert j.run('evening',False,datetime(2026,11,10,19,17,tzinfo=TAIPEI),catch_up=True,
                 early=True)['status']=='outside_send_window'


def test_early_run_started_after_the_slot_sends_at_once(monkeypatch):
    j=setup_job(monkeypatch)
    monkeypatch.setattr(j,'quota',lambda:100)
    calls=[]
    monkeypatch.setattr(j,'push_messages',lambda *a:calls.append(a))
    r=j.run('morning',False,datetime(2026,11,10,11,30,tzinfo=TAIPEI),catch_up=True,early=True,
            sleep=lambda s:pytest.fail('no wait after the slot'))
    assert r['status']=='sent' and len(calls)==1


def early_job(monkeypatch, *, top10_at, four_at):
    """Early run whose clock jumps while building: Top 10 ready at top10_at, four-mode at four_at."""
    from app.day_trader import reporting
    j=setup_job(monkeypatch)
    clock={'now':datetime(2026,11,10,11,18,tzinfo=TAIPEI)}
    monkeypatch.setattr(j,'local_now',lambda:clock['now'])
    monkeypatch.setattr(reporting,'preferences',lambda u:{'enabled':u=='Ualice'})
    real_collect=j.collect
    def collect(*a):
        clock['now']=max(clock['now'],top10_at)  # The clock never runs backwards.
        return real_collect(*a)
    monkeypatch.setattr(j,'collect',collect)
    def refresh(user,day,**kwargs):
        clock['now']=max(clock['now'],four_at)
        return {'as_of':day,'rankings':{'long_term':[{'symbol':'2330.TW'}]}}
    monkeypatch.setattr(reporting,'refresh_cached',refresh)
    monkeypatch.setattr(reporting,'summary',lambda report:'four')
    monkeypatch.setattr(j,'four_payload',lambda report,summary:summary(report))
    monkeypatch.setattr(j,'quota',lambda:100)
    pushes=[]
    monkeypatch.setattr(j,'push',lambda *a:pushes.append('four'))
    def top10_push(*a):
        pushes.append('top10')
        clock.setdefault('top10_sent',clock['now'])
    monkeypatch.setattr(j,'push_messages',top10_push)
    def sleep(seconds):
        clock['now']+=timedelta(seconds=seconds)
    return j,clock,pushes,sleep


def test_early_four_mode_finishing_after_the_slot_never_overtakes_top10(monkeypatch):
    j,clock,pushes,sleep=early_job(monkeypatch,top10_at=datetime(2026,11,10,11,22,tzinfo=TAIPEI),
                                   four_at=datetime(2026,11,10,11,31,tzinfo=TAIPEI))
    r=j.run('morning',False,clock['now'],catch_up=True,early=True,sleep=sleep)
    assert pushes==['top10','four'] and r['status']=='sent'
    # Top 10 was ready with less than FOUR_BUDGET left: it went out at 11:30, before four-mode ran.
    assert clock['top10_sent']==datetime(2026,11,10,11,30,tzinfo=TAIPEI)


def test_early_hold_rechecks_subscription_after_the_wait(monkeypatch):
    from app.services import market_recommendations as mr
    j,clock,pushes,sleep=early_job(monkeypatch,top10_at=datetime(2026,11,10,11,20,tzinfo=TAIPEI),
                                   four_at=datetime(2026,11,10,11,21,tzinfo=TAIPEI))
    def sleep_and_unsubscribe(seconds):
        sleep(seconds)
        mr.enable('Ualice',False)  # Turned the ranking off while the run waited.
    j.run('morning',False,clock['now'],catch_up=True,early=True,sleep=sleep_and_unsubscribe)
    assert pushes==['four']


def test_early_lost_lease_sends_nothing(monkeypatch):
    j,clock,pushes,sleep=early_job(monkeypatch,top10_at=datetime(2026,11,10,11,20,tzinfo=TAIPEI),
                                   four_at=datetime(2026,11,10,11,21,tzinfo=TAIPEI))
    renewals=[]
    def renew(key,owner,seconds):
        renewals.append(clock['now'])
        return clock['now']<datetime(2026,11,10,11,29,tzinfo=TAIPEI)  # Lost during the wait.
    monkeypatch.setattr(j,'renew_lease',renew)
    with pytest.raises(j.RankingBlocked) as caught:
        j.run('morning',False,clock['now'],catch_up=True,early=True,sleep=sleep)
    assert caught.value.reason=='worker_lease_lost' and pushes==[]
    assert not any(e['sent'] for k in ('recommendations:outbox:2026-11-10:morning:Ualice',)
                   for e in (get(k) or {'messages':[]})['messages'])


def test_early_run_waits_for_the_slot_when_a_market_is_missing(monkeypatch):
    from app.providers import taiwan_official
    j,clock,pushes,sleep=early_job(monkeypatch,top10_at=datetime(2026,11,10,11,31,tzinfo=TAIPEI),
                                   four_at=datetime(2026,11,10,11,32,tzinfo=TAIPEI))
    calls=[]
    def snapshot(market,**k):
        calls.append(clock['now'])
        if market=='TWO' and clock['now']<datetime(2026,11,10,11,30,tzinfo=TAIPEI):
            return {'_meta':{'complete':False}}  # Not published yet at 11:18.
        return {'2412' if market=='TW' else '6488':{'date':'2026-11-09','close':100,'name':'stock'},'_meta':{'complete':True}}
    monkeypatch.setattr(taiwan_official,'snapshot',snapshot)
    monkeypatch.setattr(taiwan_official,'dated_tpex_snapshot',lambda day:{})
    r=j.run('morning',False,clock['now'],catch_up=True,early=True,sleep=sleep)
    assert r['status']=='sent' and pushes==['top10','four']
    assert any(t>=datetime(2026,11,10,11,30,tzinfo=TAIPEI) for t in calls)  # Fetched again at the slot.


def test_early_direct_send_after_the_slot_still_rechecks_subscription(monkeypatch):
    from app.day_trader import reporting
    j,clock,pushes,sleep=early_job(monkeypatch,top10_at=datetime(2026,11,10,11,20,tzinfo=TAIPEI),
                                   four_at=datetime(2026,11,10,11,33,tzinfo=TAIPEI))
    real=reporting.refresh_cached
    def refresh_then_unsubscribe(user,day,**kwargs):
        out=real(user,day,**kwargs)
        monkeypatch.setattr(reporting,'preferences',lambda u:{'enabled':False})  # Turned off at 11:33.
        return out
    monkeypatch.setattr(reporting,'refresh_cached',refresh_then_unsubscribe)
    j.run('morning',False,clock['now'],catch_up=True,early=True,sleep=sleep)
    assert pushes==['top10']


def test_early_precheck_failure_does_not_block_the_reports(monkeypatch):
    j,clock,pushes,sleep=early_job(monkeypatch,top10_at=datetime(2026,11,10,11,20,tzinfo=TAIPEI),
                                   four_at=datetime(2026,11,10,11,21,tzinfo=TAIPEI))
    calls=[]
    def flaky(*a,**k):
        calls.append(1)
        raise RuntimeError('snapshot store down')
    monkeypatch.setattr(j,'_snapshots_complete',flaky)
    r=j.run('morning',False,clock['now'],catch_up=True,early=True,sleep=sleep)
    assert calls and r['status']=='sent' and pushes==['top10','four']


@pytest.mark.parametrize('ready', [(11,20,0), (11,21,59), (11,22,0)])
def test_early_top10_always_goes_out_before_four_mode_is_built(monkeypatch, ready):
    """Whenever Top 10 is held, it goes out at the slot before four-mode is built, so a slow
    four-mode (its budget is checked per member) can never delay Top 10."""
    j,clock,pushes,sleep=early_job(monkeypatch,top10_at=datetime(2026,11,10,*ready,tzinfo=TAIPEI),
                                   four_at=datetime(2026,11,10,11,31,tzinfo=TAIPEI))
    built=[]
    from app.day_trader import reporting
    real=reporting.refresh_cached
    monkeypatch.setattr(reporting,'refresh_cached',lambda *a,**k:(built.append(clock['now']),real(*a,**k))[1])
    r=j.run('morning',False,clock['now'],catch_up=True,early=True,sleep=sleep)
    slot=datetime(2026,11,10,11,30,tzinfo=TAIPEI)
    assert r['status']=='sent' and pushes==['top10','four']
    assert clock['top10_sent']==slot and built[0]>=slot


def test_early_partial_market_file_waits_for_the_slot(monkeypatch):
    """Evening: TWO has target-day rows at 19:18 but is still marked partial: build at 19:30."""
    from app.providers import taiwan_official
    j,clock,pushes,sleep=early_job(monkeypatch,top10_at=datetime(2026,11,10,19,31,tzinfo=TAIPEI),
                                   four_at=datetime(2026,11,10,19,32,tzinfo=TAIPEI))
    clock['now']=datetime(2026,11,10,19,18,tzinfo=TAIPEI)
    calls=[]
    def snapshot(market,**k):
        calls.append(clock['now'])
        done=market=='TW' or clock['now']>=datetime(2026,11,10,19,30,tzinfo=TAIPEI)
        return {'2412' if market=='TW' else '6488':{'date':'2026-11-10','close':100,'name':'stock'},
                '_meta':{'complete':done}}
    monkeypatch.setattr(taiwan_official,'snapshot',snapshot)
    monkeypatch.setattr(taiwan_official,'dated_tpex_snapshot',lambda day:{})
    j.run('evening',False,clock['now'],catch_up=True,early=True,sleep=sleep)
    assert any(t>=datetime(2026,11,10,19,30,tzinfo=TAIPEI) for t in calls)  # Fetched again at the slot.


def test_early_one_failed_recheck_does_not_stop_the_others(monkeypatch):
    from app.day_trader import reporting
    j,clock,pushes,sleep=early_job(monkeypatch,top10_at=datetime(2026,11,10,11,20,tzinfo=TAIPEI),
                                   four_at=datetime(2026,11,10,11,21,tzinfo=TAIPEI))
    real=j.can_use_personal
    def flaky(user):
        if clock['now']>=datetime(2026,11,10,11,30,tzinfo=TAIPEI) and not clock.get('failed'):
            clock['failed']=True
            raise RuntimeError('one member read failed')
        return real(user)
    monkeypatch.setattr(j,'can_use_personal',flaky)
    m.enable('Ubob',True)  # Two held Top 10 pushes; the first member's re-check fails.
    real_refresh=reporting.refresh_cached
    monkeypatch.setattr(reporting,'refresh_cached',lambda *a,**k:(pushes.append('build_four'),real_refresh(*a,**k))[1])
    with pytest.raises(RuntimeError):
        j.run('morning',False,clock['now'],catch_up=True,early=True,sleep=sleep)
    # The other member's Top 10 still went out at the slot, before four-mode was built;
    # the failure is reported at the end.
    assert clock['failed'] and pushes[:2]==['top10','build_four']


def test_early_wait_never_touches_the_database(monkeypatch):
    """Between the renewal before the wait and the slot, no lease renewal or other DB call."""
    import app.db as db
    j,clock,pushes,sleep=early_job(monkeypatch,top10_at=datetime(2026,11,10,11,20,tzinfo=TAIPEI),
                                   four_at=datetime(2026,11,10,11,21,tzinfo=TAIPEI))
    waiting={'on':False}
    def watched_sleep(seconds):
        waiting['on']=True
        sleep(seconds)
        waiting['on']=False
    touched=[]
    real_session=db.Session
    class Spy:
        def __call__(self,*a,**k):
            if waiting['on']:touched.append('session')
            return real_session(*a,**k)
        def begin(self,*a,**k):
            if waiting['on']:touched.append('begin')
            return real_session.begin(*a,**k)
    monkeypatch.setattr(db,'Session',Spy())
    real_read=db.ReadSession
    def read_spy(*a,**k):
        if waiting['on']:touched.append('read')
        return real_read(*a,**k)
    monkeypatch.setattr(db,'ReadSession',read_spy)
    real_renew=j.renew_lease
    def renew(*a):
        if waiting['on']:touched.append('renew')
        return real_renew(*a)
    monkeypatch.setattr(j,'renew_lease',renew)
    r=j.run('morning',False,clock['now'],catch_up=True,early=True,sleep=watched_sleep)
    assert r['status']=='sent' and touched==[]


def test_early_rechecks_and_builds_once_the_late_market_arrives(monkeypatch):
    """TWO still partial at 19:18 but complete by 19:23: build then, push at 19:30 (not build at 19:30)."""
    from app.providers import taiwan_official
    from app.day_trader import reporting
    j,clock,pushes,sleep=early_job(monkeypatch,top10_at=datetime(2026,11,10,19,24,tzinfo=TAIPEI),
                                   four_at=datetime(2026,11,10,19,32,tzinfo=TAIPEI))
    clock['now']=datetime(2026,11,10,19,18,tzinfo=TAIPEI)
    calls=[]
    def snapshot(market,**k):
        calls.append(clock['now'])
        done=market=='TW' or clock['now']>=datetime(2026,11,10,19,23,tzinfo=TAIPEI)
        return {'2412' if market=='TW' else '6488':{'date':'2026-11-10','close':100,'name':'stock'},
                '_meta':{'complete':done}}
    monkeypatch.setattr(taiwan_official,'snapshot',snapshot)
    monkeypatch.setattr(taiwan_official,'dated_tpex_snapshot',lambda day:{})
    built=[]
    real_collect=j.collect
    monkeypatch.setattr(j,'collect',lambda *a:(built.append(clock['now']),real_collect(*a))[1])
    r=j.run('evening',False,clock['now'],catch_up=True,early=True,sleep=sleep)
    slot=datetime(2026,11,10,19,30,tzinfo=TAIPEI)
    assert r['status']=='sent' and pushes[0]=='top10' and clock['top10_sent']==slot
    assert built and built[0]<slot              # Built before the slot, once the data was in.
    assert max(calls)<slot                      # No second wait-and-fetch at the slot.


def test_early_failed_look_keeps_waiting_instead_of_building_on_old_data(monkeypatch, capsys):
    """Codex 25-item review 04: a snapshot read that fails at 19:18 used to count as 'complete',
    so Top 10 was built at once from whatever was cached. Now it keeps looking every 2 minutes."""
    from app.providers import taiwan_official
    j,clock,pushes,sleep=early_job(monkeypatch,top10_at=datetime(2026,11,10,19,24,tzinfo=TAIPEI),
                                   four_at=datetime(2026,11,10,19,32,tzinfo=TAIPEI))
    clock['now']=datetime(2026,11,10,19,18,tzinfo=TAIPEI)
    def snapshot(market,**k):
        if clock['now']<datetime(2026,11,10,19,21,tzinfo=TAIPEI):
            raise TimeoutError('read timed out')
        return {'2412' if market=='TW' else '6488':{'date':'2026-11-10','close':100,'name':'stock'},
                '_meta':{'complete':True}}
    monkeypatch.setattr(taiwan_official,'snapshot',snapshot)
    monkeypatch.setattr(taiwan_official,'dated_tpex_snapshot',lambda day:{})
    real_complete=j._snapshots_complete
    def complete(rows,target,*a):   # The completeness check itself failing (bad row shape, etc.).
        if clock['now']<datetime(2026,11,10,19,21,tzinfo=TAIPEI):
            raise ValueError('bad snapshot shape')
        return real_complete(rows,target,*a)
    monkeypatch.setattr(j,'_snapshots_complete',complete)
    built=[]
    real_collect=j.collect
    monkeypatch.setattr(j,'collect',lambda *a:(built.append(clock['now']),real_collect(*a))[1])
    r=j.run('evening',False,clock['now'],catch_up=True,early=True,sleep=sleep)
    slot=datetime(2026,11,10,19,30,tzinfo=TAIPEI)
    assert r['status']=='sent' and clock['top10_sent']==slot
    assert built and datetime(2026,11,10,19,21,tzinfo=TAIPEI)<=built[0]<slot
    out=capsys.readouterr().out
    assert "'ready_after_checks'" in out and "'fetch_errors': 2" in out and "'top10_seconds'" in out and "'top10_symbols'" in out


def _dated(codes, day='2026-11-10', source='TWSE_MI_INDEX', dated=None):
    out = {c: {'date': day, 'close': 10.0, 'name': c} for c in codes}
    out['_meta'] = {'complete': False, 'source': source,
                    'dated_codes': sorted(codes if dated is None else dated)}
    return out


def test_early_ready_accepts_the_dated_official_report_covering_the_universe():
    """12-22/12-23 evenings: TWSE's openapi file still held the previous session at 19:30, so the
    early build waited for nothing and then built from the same MI_INDEX rows at 19:30."""
    import jobs.recommend as j
    from datetime import date
    target = date(2026, 11, 10)
    universe = {'TW': {f'{1000 + i}' for i in range(100)}, 'TWO': {'6488'}}
    two = {'6488': {'date': '2026-11-10', 'close': 5.0}, '_meta': {'complete': True}}
    seen = {}
    full = {'TW': _dated(universe['TW']), 'TWO': two}
    assert j._snapshots_complete(full, target, universe, seen) and seen == {'TW': 1.0}
    short = {'TW': _dated(sorted(universe['TW'])[:97]), 'TWO': two}      # 97% < 98%
    assert not j._snapshots_complete(short, target, universe)
    edge = {'TW': _dated(sorted(universe['TW'])[:98]), 'TWO': two}       # 98%
    assert j._snapshots_complete(edge, target, universe)
    # Without a verified universe, or from any other partial source: complete files only, as before.
    assert not j._snapshots_complete(full, target, None)
    assert not j._snapshots_complete({'TW': _dated(universe['TW'], source='openapi_cut_short'), 'TWO': two},
                                     target, universe)
    # Mixed provenance: 90% from the dated report plus cached rows is not 98% of the report.
    mixed = {'TW': _dated(universe['TW'], dated=sorted(universe['TW'])[:90]), 'TWO': two}
    assert not j._snapshots_complete(mixed, target, universe)
    # A dated report for another day never counts.
    assert not j._snapshots_complete({'TW': _dated(universe['TW'], day='2026-11-09'), 'TWO': two},
                                     target, universe)
    # The report stays marked partial: readiness is not completeness.
    assert full['TW']['_meta']['complete'] is False


def test_early_universe_reads_only_complete_stored_lists(monkeypatch):
    import jobs.recommend as j
    docs = {'universe:small:TW': {'complete': True, 'rows': [{'symbol': '2330.TW'}, {'symbol': '0050.TW'}]},
            'universe:small:TWO': {'complete': True, 'rows': [{'symbol': '6488.TWO'}]}}
    monkeypatch.setattr(j, 'get', lambda key, default=None: docs.get(key, default))
    assert j._early_universe() == {'TW': {'2330', '0050'}, 'TWO': {'6488'}}
    import app.services.market_coverage as mc
    monkeypatch.setattr(mc, 'registry', lambda record, market: {'1111': {}} if market == 'TW' else {})
    assert j._early_universe() == {'TW': {'2330', '0050', '1111'}, 'TWO': {'6488'}}
    monkeypatch.setattr(mc, 'registry', lambda record, market: {})
    docs['universe:small:TWO'] = {**docs['universe:small:TWO'], 'complete': False}
    assert j._early_universe() is None
    del docs['universe:small:TWO']
    assert j._early_universe() is None


def test_evening_builds_early_from_the_dated_twse_report(monkeypatch, capsys):
    from app.providers import taiwan_official
    j,clock,pushes,sleep=early_job(monkeypatch,top10_at=datetime(2026,11,10,19,21,tzinfo=TAIPEI),
                                   four_at=datetime(2026,11,10,19,22,tzinfo=TAIPEI))
    clock['now']=datetime(2026,11,10,19,18,tzinfo=TAIPEI)
    def snapshot(market,**k):
        if market=='TW':   # openapi still on the previous session
            return {'2412':{'date':'2026-11-09','close':100,'name':'stock'},'_meta':{'complete':True}}
        return {'6488':{'date':'2026-11-10','close':100,'name':'stock'},'_meta':{'complete':True}}
    monkeypatch.setattr(taiwan_official,'snapshot',snapshot)
    monkeypatch.setattr(taiwan_official,'dated_tw_snapshot',lambda day:_dated(['2412'],day=str(day)))
    monkeypatch.setattr(taiwan_official,'dated_tpex_snapshot',lambda day:{})
    monkeypatch.setattr(j,'_early_universe',lambda:{'TW':{'2412'},'TWO':{'6488'}})
    built=[]
    real_collect=j.collect
    monkeypatch.setattr(j,'collect',lambda *a:(built.append(clock['now']),real_collect(*a))[1])
    r=j.run('evening',False,clock['now'],catch_up=True,early=True,sleep=sleep)
    assert r['status']=='sent' and built and built[0]<datetime(2026,11,10,19,20,tzinfo=TAIPEI)
    assert clock['top10_sent']==datetime(2026,11,10,19,30,tzinfo=TAIPEI)   # still held to the slot
    assert "'dated_coverage': {'TW': 1.0}" in capsys.readouterr().out


def test_early_ready_counts_codes_the_dated_report_lists_without_a_trade():
    """2026-12-29 19:30: TPEx listed 28 of ~1,022 codes without a trade, so even a full dated
    report covered 97.3% and the early build never started (push 19:34). Listed without a
    close is an answer for that day: it counts, a code missing from the report does not."""
    import jobs.recommend as j
    from datetime import date
    target = date(2026, 11, 10)
    universe = {'TW': {'2330'}, 'TWO': {f'{6000 + i}' for i in range(100)}}
    tw = {'2330': {'date': '2026-11-10', 'close': 5.0}, '_meta': {'complete': True}}
    codes = sorted(universe['TWO'])
    two = _dated(codes[:96], source='TPEX_DAILY_QUOTES')
    seen = {}
    assert not j._snapshots_complete({'TW': tw, 'TWO': two}, target, universe, seen) and seen == {'TWO': 0.96}
    two['_meta']['dated_no_close'] = codes[96:99]          # 3 listed without a trade, 1 absent
    assert j._snapshots_complete({'TW': tw, 'TWO': two}, target, universe, seen) and seen == {'TWO': 0.99}
    two['_meta']['dated_no_close'] = codes[96:97]           # 97%: still waits
    assert not j._snapshots_complete({'TW': tw, 'TWO': two}, target, universe)


@pytest.mark.parametrize('budget, kept', [(90, ['archive factors','archive four']), (-1, [])])
def test_research_archive_is_written_after_every_push(monkeypatch, budget, kept):
    from app.day_trader import reporting
    from app.services import factor_archive
    from app.providers import taiwan_official
    j=setup_job(monkeypatch)
    monkeypatch.setattr(taiwan_official,'snapshot',lambda market,**k:{
        '2412' if market=='TW' else '6488':{'date':'2026-11-10','close':100,'name':'stock'},'_meta':{'complete':True}})
    clock={'now':datetime(2026,11,10,19,18,tzinfo=TAIPEI)}
    monkeypatch.setattr(j,'local_now',lambda:clock['now'])
    monkeypatch.setattr(reporting,'preferences',lambda u:{'enabled':u=='Ualice'})
    monkeypatch.setattr(reporting,'refresh_cached',lambda user,day,**kwargs:{'as_of':day,'rankings':{'long_term':[{'symbol':'2330.TW'}]}})
    monkeypatch.setattr(reporting,'summary',lambda report:'four')
    monkeypatch.setattr(j,'four_payload',lambda report,summary:summary(report))
    monkeypatch.setattr(j,'quota',lambda:100)
    order=[]
    monkeypatch.setattr(j,'push',lambda *a:order.append('four'))
    monkeypatch.setattr(j,'push_messages',lambda *a:order.append('top10'))
    def failed(*a,**k):
        order.append('archive factors');return 'failed_X'
    monkeypatch.setattr(factor_archive,'keep_factors',failed)
    monkeypatch.setattr(factor_archive,'keep',lambda *a:order.append('archive four') or 'kept')
    def sleep(seconds):clock['now']+=timedelta(seconds=seconds)
    monkeypatch.setattr(j,'ARCHIVE_SECONDS',budget)
    result=j.run('evening',False,clock['now'],catch_up=True,early=True,sleep=sleep)
    assert result['status']=='sent'   # A failed archive changes nothing for the reports.
    assert order==['top10','four',*kept]
