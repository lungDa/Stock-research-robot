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


def test_four_only_subscriber_generates_report_without_market_fetch(monkeypatch):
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
    monkeypatch.setattr(reporting,'refresh_cached',lambda u,d:{'as_of':d,'rankings':{'long_term':[{'symbol':'2330.TW'}]}})
    result=recommend.run('morning',dry_run=True)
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
