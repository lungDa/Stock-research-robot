from app.day_trader.reporting import summary
import pytest
pytestmark=pytest.mark.usefixtures('taiwan_market')

def test_missing_report_does_not_send():
    assert summary({}) is None
    assert summary({"rankings":{}}) is None

def test_empty_lists_report_data_gap_not_fake_top_ten():
    text=summary({"as_of":"2026-11-11","rankings":{}})
    assert text.count("資料不足，暫不排名")==1
    assert "綜合、長期、波段、當沖：資料不足，暫不排名" in text
    assert "研究用途" not in text and "規則：" not in text


def test_cache_refresh_partial_data_and_tenant_scope(monkeypatch):
    from app.day_trader.reporting import refresh_cached,latest
    from app.services import watchlist,research,multifactor
    from app.services.freshness import local_now
    day=str(local_now().date())
    monkeypatch.setattr(watchlist,'watches',lambda user:['2330.TW','2317.TW','6488.TWO'])
    def quotes(symbols):
        return [{'symbol':s,'date':day,'price':100,'rating':{'checks':[
            {'metric':'eps_latest','weight':10,'passed':True if s=='2330.TW' else None},
            {'metric':'price_ma20','weight':10,'passed':True}]}} for s in symbols[:2]]
    monkeypatch.setattr(research,'quotes_for',quotes)
    monkeypatch.setattr(multifactor,'rated_many',lambda rows,user:rows)
    report=refresh_cached('alice')
    assert [r['symbol'] for r in report['rankings']['combined']]==['2330.TW']
    assert report['skipped']['missing_quote']==1
    assert report['skipped']['missing_fundamentals']==1
    assert report['rankings']['intraday']==[]
    assert [r['symbol'] for r in report['rankings']['swing']]==['2317.TW','2330.TW']  # tie -> symbol order
    assert report['mode_status']=={'intraday':'awaiting_minute_feed'}
    assert latest('bob')=={}
    assert latest('alice')==report
    assert not any(refresh_cached('alice','2000-01-01')['rankings'].values())


def test_four_only_subscriber_generates_report_from_target_day_snapshots(monkeypatch):
    from jobs import recommend
    from app.day_trader import reporting
    from app.services.freshness import local_now
    day=local_now().date()
    monkeypatch.setattr(recommend,'is_session',lambda d:True)
    monkeypatch.setattr(recommend,'target_day',lambda d,slot:day)
    monkeypatch.setattr(recommend,'member_users',lambda:['alice'])
    monkeypatch.setattr(recommend,'can_use_personal',lambda u:True)
    monkeypatch.setattr(recommend,'preferences',lambda u:{'enabled':False})
    monkeypatch.setattr(reporting,'preferences',lambda u:{'enabled':True})
    fetched=[]
    monkeypatch.setattr(recommend,'ranking_snapshots',lambda target:fetched.append(target) or {'TW':{},'TWO':{}})
    seen={}
    def refresh(u,d,**k):
        seen.update(k)
        return {'as_of':d,'rankings':{'long_term':[{'symbol':'2330.TW'}]}}
    monkeypatch.setattr(reporting,'refresh_cached',refresh)
    result=recommend.run('morning',dry_run=True)
    assert fetched==[day] and seen['snapshots']=={'TW':{},'TWO':{}}
    assert result['four_reports']==1
    assert result['reports']==[]
    assert result['four_mode_rows']=={'combined':0,'long_term':1,'swing':0,'intraday':0}



def test_compact_four_mode_summary_retains_ranked_order_and_scope():
    text = summary({'as_of': '2026-11-11', 'scope': 'personal_watchlist',
                    'rankings': {'combined': [{'symbol': '2330.TW'}, {'symbol': '2412.TW'}],
                                 'long_term': [{'symbol': '2002.TW'}]}})
    assert text == ('股海燈塔｜四模式研究排名\n行情日 2026-11-11\n僅個人追蹤清單，非全市場。\n'
                    '綜合：2330.TW、2412.TW\n長期：2002.TW\n波段、當沖：資料不足，暫不排名。')


def test_intraday_without_minute_feed_says_awaiting_not_data_gap():
    text = summary({'as_of': '2026-12-11', 'scope': 'personal_watchlist',
                    'mode_status': {'intraday': 'awaiting_minute_feed'},
                    'rankings': {'combined': [{'symbol': '2330.TW'}],
                                 'long_term': [{'symbol': '2330.TW'}],
                                 'swing': [{'symbol': '2330.TW'}]}})
    assert text.endswith('波段：2330.TW\n當沖：待接分鐘行情。')
    assert '資料不足' not in text


def test_four_mode_cards_label_awaiting_minute_feed():
    from app.day_trader.ranking import LABELS
    from app.services.line_cards import four_mode_cards
    cards = four_mode_cards({'as_of': '2026-12-11', 'mode_status': {'intraday': 'awaiting_minute_feed'},
                             'rankings': {'combined': [{'symbol': '2330.TW', 'name': '台積電'}]}}, LABELS)
    dumped = [str(c) for c in cards]
    assert '待接分鐘行情' in dumped[3] and '資料不足' not in dumped[3]
    assert '資料不足' in dumped[1] and '資料不足' in dumped[2]


def test_swing_skips_symbol_with_unevaluated_daily_condition(monkeypatch):
    from app.day_trader.reporting import refresh_cached
    from app.services import watchlist,research,multifactor
    from app.services.freshness import local_now
    day=str(local_now().date())
    monkeypatch.setattr(watchlist,'watches',lambda user:['2330.TW','2317.TW'])
    def quotes(symbols):
        return [{'symbol':s,'date':day,'price':100,'rating':{'checks':[
            {'metric':'eps_latest','weight':10,'passed':True},
            {'metric':'price_ma20','weight':10,'passed':True},
            {'metric':'ma20_ma60','weight':10,'passed':False if s=='2330.TW' else None}]}} for s in symbols]
    monkeypatch.setattr(research,'quotes_for',quotes)
    monkeypatch.setattr(multifactor,'rated_many',lambda rows,user:rows)
    report=refresh_cached('carol')
    assert [r['symbol'] for r in report['rankings']['swing']]==['2330.TW']
    assert report['rankings']['swing'][0]['technical_score']==50
    assert report['skipped']['missing_daily_conditions']==1


def test_stale_cached_stock_is_replaced_by_target_day_snapshot_row(monkeypatch):
    from app.day_trader import reporting
    from app.services import market_recommendations as mr
    calls=[]
    def collect(symbols,snapshots,target,user,deadline):
        calls.append(list(symbols))
        return [({'symbol':'2330.TW','date':target,'kind':'STOCK'},{})],{}
    monkeypatch.setattr(mr,'collect',collect)
    quotes=[{'symbol':'2330.TW','date':'2026-12-15'},{'symbol':'2412.TW','date':'2026-12-14'}]
    out,rebuilt=reporting._target_day_quotes(quotes,['2330.TW','2412.TW','0050.TW'],'alice','2026-12-14',{},0)
    assert calls==[['2330.TW','0050.TW']] and rebuilt==1
    assert [q['symbol'] for q in out]==['2330.TW','2412.TW']
    assert out[0]['date']=='2026-12-14'


def test_no_rebuild_when_cached_quotes_match_target(monkeypatch):
    from app.day_trader import reporting
    from app.services import market_recommendations as mr
    monkeypatch.setattr(mr,'collect',lambda *a:(_ for _ in ()).throw(AssertionError('should not collect')))
    monkeypatch.setattr(reporting,'_with_month_history',lambda data,day:data)
    quotes=[{'symbol':'2330.TW','date':'2026-12-14','ma20':1.0,'ma60':1.0}]
    out,rebuilt=reporting._target_day_quotes(quotes,['2330.TW'],'alice','2026-12-14',{},0)
    # Kept (no collect), but without daily conditions: no verified gap-free history.
    assert rebuilt==0 and out[0]['symbol']=='2330.TW' and out[0]['ma60'] is None


def _month_rows(start_day, count):
    from datetime import date, timedelta
    day = date.fromisoformat(start_day)
    rows = []
    from app.day_trader.reporting import UNPLANNED_CLOSURES
    while len(rows) < count:
        # Weekdays except unplanned closures (no exchange rows on those days).
        if day.weekday() < 5 and day.isoformat() not in UNPLANNED_CLOSURES:
            rows.append({'date': day.isoformat(), 'close': 100.0 + len(rows) % 3, 'volume': 1000.0})
        day += timedelta(days=1)
    return rows


def _patch_months(monkeypatch, rows, previous='2026-12-11'):
    from app import db
    from app.services import market_recommendations as mr
    from app.providers import corporate_actions as ca
    months = {}
    for r in rows:
        months.setdefault(r['date'][:7].replace('-', ''), []).append(r)
    monkeypatch.setattr(db, 'get_many', lambda keys: {
        k: {'at': 0, 'data': months.get(k.rsplit(':', 1)[1], [])} for k in keys})
    from datetime import date
    monkeypatch.setattr('app.day_trader.reporting.is_session', lambda day: day.weekday() < 5)
    from app.day_trader import reporting
    reporting._SESSIONS.clear(); reporting._PREVIOUS.clear()
    monkeypatch.setattr(ca, 'attach', lambda data, read=None: {**data, 'adjustment_status': 'verified'})


def test_month_history_appends_target_close_after_previous_session(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-11']
    _patch_months(monkeypatch, rows)
    out = reporting._with_month_history({'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0}, '2026-12-14')
    assert out['adjustment_status'] == 'verified'
    assert out['history'][-1] == {'date': '2026-12-14', 'close': 105.0, 'volume': None}
    assert out['ma20'] is not None and out['ma60'] is not None


def test_month_history_with_gap_before_target_is_left_unchanged(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-10']
    _patch_months(monkeypatch, rows)
    data = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0}
    assert reporting._with_month_history(data, '2026-12-14') is data


def test_month_history_rejects_target_close_mismatch(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-14']
    _patch_months(monkeypatch, rows)
    data = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 999.0}
    assert reporting._with_month_history(data, '2026-12-14') is data


def test_month_history_with_missing_middle_session_is_left_unchanged(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-11' and r['date'] != '2026-11-20']
    _patch_months(monkeypatch, rows)
    data = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0}
    assert reporting._with_month_history(data, '2026-12-14') is data


def test_same_date_quote_differing_from_official_is_rebuilt(monkeypatch):
    from app.day_trader import reporting
    from app.services import market_recommendations as mr
    calls = []
    monkeypatch.setattr(mr, 'collect', lambda symbols, *a: calls.append(list(symbols)) or ([], {}))
    monkeypatch.setattr(reporting, '_with_month_history', lambda data, day: data)
    quotes = [{'symbol': '2330.TW', 'date': '2026-12-14', 'price': 99.0, 'adjustment_status': 'verified'}]
    snaps = {'TW': {'2330': {'date': '2026-12-14', 'close': 100.0}}}
    out, _ = reporting._target_day_quotes(quotes, ['2330.TW'], 'alice', '2026-12-14', snaps, 0)
    assert calls == [['2330.TW']] and out == []


def test_public_reason_codes_never_echo_raw_text(monkeypatch):
    from app.day_trader import reporting
    quotes = [{'symbol': '2330.TW', 'date': '2026-12-14', 'price': 100.0, 'adjustment_status': 'missing',
               'adjustment_reason': "could not convert string to float: 'SECRET'",
               'rating': {'checks': [{'metric': 'price_ma20', 'passed': None, 'weight': 1},
                                     {'metric': 'SECRET_metric', 'passed': None, 'weight': 1}]}}]
    monkeypatch.setattr('app.services.watchlist.watches', lambda u: ['2330.TW'])
    monkeypatch.setattr('app.services.research.quotes_for', lambda symbols: quotes)
    monkeypatch.setattr('app.services.multifactor.rated_many', lambda items, user: items)
    monkeypatch.setattr('app.services.freshness.market_usable', lambda q, *a: True)
    monkeypatch.setattr('app.db.get_many', lambda keys: {})
    monkeypatch.setattr(reporting, 'put', lambda *a: None)
    monkeypatch.setattr(reporting, '_checked_daily', lambda quotes, gaps=None: quotes)
    reasons = reporting.refresh_cached('alice', '2026-12-14')['missing_reasons']
    assert 'SECRET' not in str(reasons)
    assert reasons['adjustment'] == {'other': 1}


def test_verified_quote_with_history_gap_loses_daily_conditions(monkeypatch):
    from app.day_trader import reporting
    from app.services import market_recommendations as mr
    monkeypatch.setattr('app.day_trader.reporting.is_session', lambda day: day.weekday() < 5)
    reporting._SESSIONS.clear()
    monkeypatch.setattr(reporting, '_with_month_history', lambda data, day: data)
    full = [{'date': r['date'], 'close': r['close']} for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-14']
    good = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 1.0, 'adjustment_status': 'verified',
            'ma20': 1.0, 'ma60': 1.0, 'history': full}
    gap = {**good, 'symbol': '2317.TW', 'history': [r for r in full if r['date'] != '2026-11-20']}
    out, _ = reporting._target_day_quotes([good, gap], ['2330.TW', '2317.TW'], 'alice', '2026-12-14', {}, 0)
    assert out[0]['ma60'] == 1.0 and out[1]['ma60'] is None
    reporting._SESSIONS.clear()


def test_stripped_daily_conditions_stay_stripped_through_rating_enrich(monkeypatch):
    """Rating runs enrich() -> corporate_actions.attach() again; a gapped
    history must not get its MA back there."""
    from app.day_trader import reporting
    from app.providers import corporate_actions as ca
    from app.services.analysis import enrich
    full = [{'date': r['date'], 'close': 100.0, 'volume': 1.0} for r in _month_rows('2026-09-01', 90)
            if r['date'] <= '2026-12-14' and r['date'] != '2026-11-20']
    data = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 100.0, 'kind': 'STOCK', 'history': full,
            'adjustment_status': 'verified', 'ma20': 100.0, 'ma60': 100.0, 'volatility': 1.0}
    stripped = reporting._without_daily(data)
    monkeypatch.setattr(ca, 'feed_state', lambda read, symbol, feed: {
        'status': 'ok', 'coverage_windows': [{'start': '2000-01-01', 'end': '2100-01-01'}], 'events': []})
    assert ca.attach({k: v for k, v in data.items() if k != 'adjustment_status'}, lambda k, d=None: d)['adjustment_status'] == 'verified'
    again = ca.attach(stripped, lambda k, d=None: d)
    assert again['adjustment_status'] == 'missing' and again['ma60'] is None
    assert enrich(stripped, lambda k, d=None: d).get('ma60') is None


def test_stripped_quote_keeps_original_cause_code():
    from app.day_trader import reporting
    out = reporting._without_daily({'adjustment_status': 'missing', 'adjustment_reason': '公司行動資料尚未涵蓋整段日線'})
    assert out['daily_block'] == 'corporate_feed_not_covering'
    assert reporting._without_daily({'adjustment_status': 'verified'})['daily_block'] == 'history_gap'
    assert reporting._without_daily({'adjustment_status': 'missing', 'adjustment_reason': 'x SECRET'})['daily_block'] == 'other'


def test_single_stock_gap_is_still_a_gap(monkeypatch):
    from app.day_trader import reporting
    from app.services import market_recommendations as mr
    monkeypatch.setattr('app.day_trader.reporting.is_session', lambda day: day.weekday() < 5)
    reporting._SESSIONS.clear()
    monkeypatch.setattr(reporting, '_with_month_history', lambda data, day: data)
    rows = [{'date': r['date'], 'close': 1.0} for r in _month_rows('2026-09-01', 90)
            if r['date'] <= '2026-12-14' and r['date'] != '2026-11-20']
    a = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 1.0, 'adjustment_status': 'verified',
         'ma20': 1.0, 'ma60': 1.0, 'history': rows}
    gaps = {}
    out, _ = reporting._target_day_quotes([a], ['2330.TW'], 'alice', '2026-12-14', {}, 0, gaps=gaps)
    assert out[0]['ma60'] is None and out[0]['daily_problem'] == 'gap'
    assert gaps == {'2026-11-20': 1}
    reporting._SESSIONS.clear()


def test_typhoon_closures_are_not_sessions_for_the_daily_check(monkeypatch):
    from datetime import date
    from app.day_trader import reporting
    from app.services import market_recommendations as mr
    monkeypatch.setattr('app.day_trader.reporting.is_session', lambda day: day.weekday() < 5)
    reporting._SESSIONS.clear()
    assert reporting._is_session(date(2026, 10, 23)) is False
    assert reporting._is_session(date(2026, 7, 10)) is False
    assert reporting._is_session(date(2026, 10, 22)) is True
    rows = [{'date': r['date'], 'close': 1.0} for r in _month_rows('2026-09-01', 90)
            if r['date'] <= '2026-12-14' and r['date'] != '2026-10-23']
    assert reporting._continuous(rows, '2026-12-14')
    reporting._SESSIONS.clear()


def test_month_rebuild_after_typhoon_closure_uses_session_before_it(monkeypatch):
    from app.day_trader import reporting
    from app.services import market_recommendations as mr
    rows = [r for r in _month_rows('2026-04-01', 80) if r['date'] <= '2026-07-09']
    _patch_months(monkeypatch, rows)
    monkeypatch.setattr('app.day_trader.reporting.is_session', lambda day: day.weekday() < 5)
    reporting._SESSIONS.clear(); reporting._PREVIOUS.clear()
    out = reporting._with_month_history({'symbol': '2330.TW', 'date': '2026-07-13', 'price': 105.0}, '2026-07-13')
    assert out['adjustment_status'] == 'verified'
    assert out['history'][-1]['date'] == '2026-07-13'
    reporting._SESSIONS.clear(); reporting._PREVIOUS.clear()


def test_calendar_network_error_degrades_to_calendar_unknown(monkeypatch):
    import requests
    from app.day_trader import reporting
    from app.services import market_recommendations as mr
    def boom(day):
        raise requests.Timeout('calendar')
    monkeypatch.setattr('app.day_trader.reporting.is_session', boom)
    reporting._SESSIONS.clear(); reporting._PREVIOUS.clear()
    monkeypatch.setattr(reporting, '_CALENDAR_DOWN', [0.0])
    monkeypatch.setattr('app.db.get_many', lambda keys: {k: {'at': 0, 'data': [{'date': '2026-12-10', 'close': 1.0}]} for k in keys})
    rows = [{'date': '2026-12-11', 'close': 1.0}, {'date': '2026-12-14', 'close': 1.0}]
    assert reporting._gap(rows, '2026-12-14') == ('calendar_unknown', '2026-12-11')
    data = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 1.0}
    assert reporting._with_month_history(data, '2026-12-14') is data
    out = reporting._checked_daily([{**data, 'adjustment_status': 'verified', 'ma60': 1.0, 'history': rows * 1}])
    assert out[0]['daily_problem'] in ('short_history', 'calendar_unknown') and out[0]['ma60'] is None
    reporting._SESSIONS.clear(); reporting._PREVIOUS.clear()


def test_persistent_calendar_failure_is_tried_once(monkeypatch):
    from app.day_trader import reporting
    from app.services import market_recommendations as mr
    from tests.test_four_rankings_reporting import _month_rows
    calls = []
    def boom(day):
        calls.append(day)
        raise TimeoutError('calendar')
    monkeypatch.setattr('app.day_trader.reporting.is_session', boom)
    monkeypatch.setattr(reporting, '_CALENDAR_DOWN', [0.0])
    monkeypatch.setattr(reporting, '_with_month_history', lambda data, day: data)
    reporting._SESSIONS.clear(); reporting._PREVIOUS.clear()
    rows = [{'date': r['date'], 'close': 1.0} for r in _month_rows('2026-07-01', 120) if r['date'] <= '2026-12-14']
    quotes = [{'symbol': f'{1000 + i}.TW', 'date': '2026-12-14', 'price': 1.0, 'adjustment_status': 'verified',
               'ma60': 1.0, 'history': rows} for i in range(30)]
    out = reporting._checked_daily(quotes)
    assert len(calls) == 1 and all(q['ma60'] is None for q in out)
    reporting._SESSIONS.clear(); reporting._PREVIOUS.clear()


def test_calendar_documents_are_read_once_per_report(monkeypatch):
    from datetime import date, timedelta
    from app.day_trader import reporting
    from app import db
    reads = []
    real = db.get
    monkeypatch.setattr(db, 'get', lambda key, default=None: reads.append(key) or real(key, default))
    db.put('recommendations:calendar:2026', {'year': 2026, 'closed': ['2026-01-01'], 'opened': []})
    reporting._SESSIONS.clear(); reporting._CALENDAR_DOCS.clear()
    monkeypatch.setattr(reporting, '_CALENDAR_DOWN', [0.0])
    day = date(2026, 9, 1)
    while day <= date(2026, 12, 14):
        reporting._is_session(day)
        day += timedelta(days=1)
    assert len(reads) <= 2
    assert reporting._is_session(date(2026, 10, 23)) is False
    reporting._SESSIONS.clear(); reporting._CALENDAR_DOCS.clear()


def test_missing_calendar_is_reread_after_a_minute(monkeypatch):
    import time as clock
    from app.day_trader import reporting
    from app import db
    now = [1000.0]
    monkeypatch.setattr(clock, 'monotonic', lambda: now[0])
    reporting._CALENDAR_DOCS.clear()
    assert reporting._calendar_read('recommendations:calendar:2099', {}) == {}
    db.put('recommendations:calendar:2099', {'year': 2099})
    now[0] += 30
    assert reporting._calendar_read('recommendations:calendar:2099', {}) == {}
    now[0] += 31
    assert reporting._calendar_read('recommendations:calendar:2099', {}) == {'year': 2099}
    reporting._CALENDAR_DOCS.clear()


def _patch_months_and_snapshots(monkeypatch, rows, snapshots):
    """Month caches from rows (empty months absent) plus dated market snapshots."""
    from app import db
    from app.providers import corporate_actions as ca
    from app.day_trader import reporting
    months = {}
    for r in rows:
        months.setdefault(r['date'][:7].replace('-', ''), []).append(r)
    reads = []

    def get_many(keys):
        keys = list(keys)
        reads.append(keys)
        out = {}
        for k in keys:
            if k.startswith('official:month:') and k.rsplit(':', 1)[1] in months:
                out[k] = {'at': 0, 'data': months[k.rsplit(':', 1)[1]]}
            elif k in snapshots:
                out[k] = snapshots[k]
        return out
    monkeypatch.setattr(db, 'get_many', get_many)
    monkeypatch.setattr('app.day_trader.reporting.is_session', lambda day: day.weekday() < 5)
    reporting._SESSIONS.clear(); reporting._PREVIOUS.clear()
    monkeypatch.setattr(ca, 'attach', lambda data, read=None: {**data, 'adjustment_status': 'verified'})
    return reads


def _snap(market, day, code, close, **extra):
    return {f'recommendations:prices:{market}:{day}': {code: {'date': day, 'close': close, **extra},
                                                       '_meta': {'complete': True}}}


def test_month_history_fills_lagging_current_month_from_dated_snapshots(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-08']
    snaps = {}
    for day, close in (('2026-12-09', 101.0), ('2026-12-10', 102.0), ('2026-12-11', 103.0)):
        snaps.update(_snap('TW', day, '2330', close))
    _patch_months_and_snapshots(monkeypatch, rows, snaps)
    out = reporting._with_month_history({'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0}, '2026-12-14')
    assert out['adjustment_status'] == 'verified' and out['ma60'] is not None
    tail = out['history'][-4:]
    assert [r['date'] for r in tail] == ['2026-12-09', '2026-12-10', '2026-12-11', '2026-12-14']
    assert [r['close'] for r in tail] == [101.0, 102.0, 103.0, 105.0]
    assert all(r['volume'] is None for r in tail)


def test_month_history_snapshot_fill_is_all_or_nothing(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-08']
    snaps = {}
    for day in ('2026-12-09', '2026-12-11'):     # 12-10 missing
        snaps.update(_snap('TW', day, '2330', 101.0))
    _patch_months_and_snapshots(monkeypatch, rows, snaps)
    data = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0}
    assert reporting._with_month_history(data, '2026-12-14') is data


def test_month_history_snapshot_rows_must_match_date_market_and_code(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-10']
    data = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0}
    for snaps in (
        {'recommendations:prices:TW:2026-12-11': {'2330': {'date': '2026-12-10', 'close': 101.0}}},  # wrong date
        _snap('TWO', '2026-12-11', '2330', 101.0),                                                    # wrong market
        _snap('TW', '2026-12-11', '2317', 101.0),                                                     # wrong code
        _snap('TW', '2026-12-11', '2330', 0),                                                         # bad close
        _snap('TW', '2026-12-11', '2330', '101'),                                                     # not a number
    ):
        _patch_months_and_snapshots(monkeypatch, rows, snaps)
        assert reporting._with_month_history(data, '2026-12-14') is data


def test_month_history_current_month_missing_filled_by_snapshots(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-08-03', 90) if r['date'] <= '2026-11-30']
    snaps = {}
    for day in ('2026-12-01', '2026-12-02', '2026-12-03'):
        snaps.update(_snap('TWO', day, '6488', 50.0))
    _patch_months_and_snapshots(monkeypatch, rows, snaps)
    out = reporting._with_month_history({'symbol': '6488.TWO', 'date': '2026-12-04', 'price': 51.0}, '2026-12-04')
    assert out['adjustment_status'] == 'verified'
    assert [r['date'] for r in out['history'][-4:]] == ['2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04']


def test_month_history_older_month_missing_is_not_filled(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-11' and not r['date'].startswith('2026-10')]
    _patch_months_and_snapshots(monkeypatch, rows, {})
    data = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0}
    assert reporting._with_month_history(data, '2026-12-14') is data


def test_month_history_snapshot_fill_is_bounded(monkeypatch):
    from app.day_trader import reporting
    reads = _patch_months_and_snapshots(monkeypatch, [], {})
    days = [f'2026-11-{d:02d}' for d in range(1, 27)]
    assert reporting._snapshot_sessions('TW', '2330', days) is None
    assert reads == []          # Too many sessions: no snapshot reads at all.
    assert reporting._snapshot_sessions('TW', '2330', []) == {}


def test_month_history_fills_gap_inside_partly_cached_older_month(monkeypatch):
    from app.day_trader import reporting
    # November cached part-way (up to 11-20), December complete up to 12-11.
    rows = [r for r in _month_rows('2026-09-01', 90)
            if r['date'] <= '2026-12-11' and not ('2026-11-20' < r['date'] < '2026-12-01')]
    snaps = {}
    for day in ('2026-11-23', '2026-11-24', '2026-11-25', '2026-11-26', '2026-11-27', '2026-11-30'):
        snaps.update(_snap('TW', day, '2330', 100.0))
    _patch_months_and_snapshots(monkeypatch, rows, snaps)
    out, why = reporting._repair_month_history({'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0}, '2026-12-14')
    assert out['adjustment_status'] == 'verified' and why == 'repaired'
    dates = [r['date'] for r in out['history']]
    assert '2026-11-27' in dates and dates[-1] == '2026-12-14'


def test_month_history_ignores_gaps_older_than_the_window(monkeypatch):
    from app.day_trader import reporting
    # A gap 150 sessions back is outside the 120-session window: not needed.
    rows = [r for r in _month_rows('2026-05-04', 170) if r['date'] <= '2026-12-11' and r['date'] != '2026-05-20']
    _patch_months_and_snapshots(monkeypatch, rows, {})
    monkeypatch.setattr('jobs.refresh_history.months', lambda day: [
        __import__('datetime').date(2026, m, 1) for m in (12, 11, 10, 9, 8, 7, 6, 5)])
    out, why = reporting._repair_month_history({'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0}, '2026-12-14')
    assert why == 'repaired' and len(out['history']) == reporting.DAILY_WINDOW


def test_month_repair_reason_codes(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-08']
    _patch_months_and_snapshots(monkeypatch, rows, {})
    data = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0}
    assert reporting._repair_month_history(data, '2026-12-14') == (data, 'snapshot_missing')
    rows = [r for r in rows if not r['date'].startswith('2026-10')]
    _patch_months_and_snapshots(monkeypatch, rows, {})
    assert reporting._repair_month_history(data, '2026-12-14') == (data, 'older_month_missing')


def test_month_repair_reasons_do_not_leak_between_calls(monkeypatch):
    """Each call returns its own reason (no shared state between stocks/users)."""
    from app.day_trader import reporting
    full = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-11']
    _patch_months_and_snapshots(monkeypatch, full, {})
    good = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0}
    bad = {'symbol': '2330.TW', 'date': '2026-12-11', 'price': 999.0}
    first = reporting._repair_month_history(bad, '2026-12-11')
    second = reporting._repair_month_history(good, '2026-12-14')
    assert first == (bad, 'target_close_mismatch') and second[1] == 'repaired'


def test_month_repair_rejects_closed_day_rows(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-11']
    data = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0}
    for closed in ('2026-11-21', '2026-10-23'):   # a Saturday; a typhoon closure
        _patch_months_and_snapshots(monkeypatch, rows + [{'date': closed, 'close': 100.0, 'volume': 1.0}], {})
        assert reporting._repair_month_history(data, '2026-12-14') == (data, 'not_continuous')


def test_month_repair_rejects_closed_target_day(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-11']
    _patch_months_and_snapshots(monkeypatch, rows, {})
    data = {'symbol': '2330.TW', 'date': '2026-12-13', 'price': 105.0}   # Sunday
    assert reporting._repair_month_history(data, '2026-12-13') == (data, 'not_continuous')


def test_gap_refuses_rows_on_closed_days(monkeypatch):
    from app.day_trader import reporting
    monkeypatch.setattr('app.day_trader.reporting.is_session', lambda day: day.weekday() < 5)
    reporting._SESSIONS.clear()
    rows = [{'date': r['date'], 'close': r['close']} for r in _month_rows('2026-09-01', 59)]
    target = rows[-1]['date']
    assert reporting._gap(rows, target) == (None, None)
    # 59 sessions + 1 Saturday row: 60 rows, but not 60 sessions.
    with_saturday = sorted(rows + [{'date': '2026-10-03', 'close': 1.0}], key=lambda r: r['date'])
    assert reporting._gap(with_saturday, target) == ('non_session_row', '2026-10-03')
    reporting._SESSIONS.clear()


def test_month_repair_duplicate_date_with_different_close(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-11']
    data = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0}
    _patch_months_and_snapshots(monkeypatch, rows + [{'date': '2026-11-20', 'close': 1.0, 'volume': 1.0}], {})
    assert reporting._repair_month_history(data, '2026-12-14') == (data, 'duplicate_close_conflict')
    same = next(r for r in rows if r['date'] == '2026-11-20')
    _patch_months_and_snapshots(monkeypatch, rows + [dict(same)], {})
    assert reporting._repair_month_history(data, '2026-12-14')[1] == 'repaired'


def test_month_repair_exception_stays_within_the_stock(monkeypatch):
    from app.day_trader import reporting
    from app.providers import corporate_actions as ca
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-11']
    _patch_months_and_snapshots(monkeypatch, rows, {})
    monkeypatch.setattr(ca, 'attach', lambda data, read=None: (_ for _ in ()).throw(OSError('db down')))
    data = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0}
    assert reporting._repair_month_history(data, '2026-12-14') == (data, 'error')


def test_month_repair_snapshot_volume_clears_volume_ratio(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-08']
    snaps = {}
    for day in ('2026-12-09', '2026-12-10', '2026-12-11'):
        snaps.update(_snap('TW', day, '2330', 101.0))
    _patch_months_and_snapshots(monkeypatch, rows, snaps)
    stale = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0, 'volume_ratio': 1.8}
    out, why = reporting._repair_month_history(stale, '2026-12-14')
    assert why == 'repaired' and out['volume_ratio'] is None and out['history_count'] == len(out['history'])


def test_month_repair_otc_stock(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-10']
    _patch_months_and_snapshots(monkeypatch, rows, _snap('TWO', '2026-12-11', '6488', 101.0))
    out, why = reporting._repair_month_history({'symbol': '6488.TWO', 'date': '2026-12-14', 'price': 105.0}, '2026-12-14')
    assert why == 'repaired' and out['history'][-2] == {'date': '2026-12-11', 'close': 101.0, 'volume': None}


def test_snapshot_fill_25_allowed_26_refused(monkeypatch):
    from app.day_trader import reporting
    days = [r['date'] for r in _month_rows('2026-10-01', 26)]
    snaps = {}
    for day in days:
        snaps.update(_snap('TW', day, '2330', 100.0))
    _patch_months_and_snapshots(monkeypatch, [], snaps)
    assert len(reporting._snapshot_sessions('TW', '2330', days[:25])) == 25
    assert reporting._snapshot_sessions('TW', '2330', days) is None


def test_snapshot_repair_matches_full_month_with_real_corporate_actions(monkeypatch):
    """Real corporate_actions.attach on a history with an ex-dividend event:
    rows removed and restored from same-day snapshots give the same adjusted
    MA20/MA60/volatility as the complete monthly history."""
    from app.day_trader import reporting
    from app.providers import corporate_actions as ca
    full = []
    for i, r in enumerate(_month_rows('2026-09-01', 90)):
        if r['date'] > '2026-12-14':
            break
        full.append({'date': r['date'], 'close': round(100 + (i % 7) - (5 if r['date'] >= '2026-11-16' else 0), 2),
                     'volume': 1000.0})
    ex_day = '2026-11-16'
    before = next(r for r in reversed(full) if r['date'] < ex_day)['close']
    event = {'date': ex_day, 'before': before, 'after': before - 5, 'feed': 'TaiwanStockDividendResult'}

    def feed_state(read, symbol, feed):
        return {'status': 'ok', 'coverage_windows': [{'start': '2026-01-01', 'end': '2026-12-31'}],
                'events': [event] if feed == 'TaiwanStockDividendResult' else []}
    target = full[-1]
    data = {'symbol': '2330.TW', 'date': target['date'], 'price': target['close']}

    def run(rows, snaps):
        _patch_months_and_snapshots(monkeypatch, rows, snaps)
        monkeypatch.setattr(ca, 'attach', reporting_attach)
        monkeypatch.setattr(ca, 'feed_state', feed_state)
        return reporting._repair_month_history(data, target['date'])

    reporting_attach = ca.attach.__wrapped__ if hasattr(ca.attach, '__wrapped__') else ca.attach
    complete, why_complete = run(full, {})
    removed = {'2026-11-13', '2026-12-02', '2026-12-10'}   # includes the pre-event close
    snaps = {}
    for r in full:
        if r['date'] in removed:
            snaps.update(_snap('TW', r['date'], '2330', r['close']))
    repaired, why = run([r for r in full if r['date'] not in removed], snaps)
    assert why_complete == why == 'repaired'
    assert complete['adjustment_status'] == repaired['adjustment_status'] == 'verified'
    for key in ('ma20', 'ma60', 'volatility', 'adjusted_close'):
        assert abs(complete[key] - repaired[key]) < 1e-9
    # A wrong pre-event close from a snapshot is caught by the event check.
    bad = dict(snaps)
    bad.update(_snap('TW', '2026-11-13', '2330', before + 1))
    wrong, why_wrong = run([r for r in full if r['date'] not in removed], bad)
    assert why_wrong == 'adjustment_failed' and wrong['adjustment_status'] != 'verified'


def test_checked_daily_records_why_repair_failed(monkeypatch):
    from app.day_trader import reporting
    rows = [r for r in _month_rows('2026-09-01', 90) if r['date'] <= '2026-12-08']
    _patch_months_and_snapshots(monkeypatch, rows, {})
    quote = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0, 'adjustment_status': 'missing',
             'adjustment_reason': '歷史日線有缺口，等待月份回補', 'history': rows}
    out = reporting._checked_daily([quote])
    assert out[0]['month_repair'] == 'snapshot_missing' and out[0]['ma60'] is None


def test_month_repair_tells_empty_caches_from_future_only_rows(monkeypatch):
    from app import db
    from app.day_trader import reporting
    data = {'symbol': '2330.TW', 'date': '2026-12-14', 'price': 105.0}
    monkeypatch.setattr(db, 'get_many', lambda keys: {k: {'at': 0, 'data': []} for k in keys})
    assert reporting._repair_month_history(data, '2026-12-14') == (data, 'all_cached_months_empty')
    future = [{'date': '2026-12-15', 'close': 1.0}]
    monkeypatch.setattr(db, 'get_many', lambda keys: {k: {'at': 0, 'data': future if k.endswith('202612') else []} for k in keys})
    assert reporting._repair_month_history(data, '2026-12-14') == (data, 'only_future_rows')
