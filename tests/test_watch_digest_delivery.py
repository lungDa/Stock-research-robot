from app.services.line_cards import visible_text
from datetime import datetime
from contextlib import nullcontext
from unittest.mock import Mock
from app.services.freshness import TAIPEI
from jobs import watch_digest

def test_evening_watch_report_sends_stale_data_with_label_and_deduplicates(monkeypatch):
    day=datetime(2026,11,25,20,0,tzinfo=TAIPEI)   # From WAIT_UNTIL (20:00) stale quotes no longer hold it back.
    sent=Mock(return_value=99)
    state={}
    monkeypatch.setattr(watch_digest,'init_db',lambda:None)
    monkeypatch.setattr(watch_digest,'is_session',lambda day:True)
    monkeypatch.setattr(watch_digest,'leased',lambda *a:nullcontext(True))
    monkeypatch.setattr(watch_digest,'subscribed',lambda:['user'])
    monkeypatch.setattr(watch_digest,'can_use_personal',lambda u:True)
    monkeypatch.setattr(watch_digest.assistant,'preferences',lambda u:{'daily_brief':True})
    monkeypatch.setattr(watch_digest,'watches',lambda u:['2330.TW'])
    monkeypatch.setattr(watch_digest.assistant,'personal_ratings',lambda u:[{'symbol':'2330.TW','price':100,'date':'2026-11-24','rating':{'grade':'觀望'}}])
    monkeypatch.setattr(watch_digest,'get',lambda key:state.get(key))
    monkeypatch.setattr(watch_digest,'quota',lambda:100)
    monkeypatch.setattr(watch_digest,'deliver',sent)
    assert watch_digest.run(day.replace(hour=18,minute=16))['status']=='outside_send_window'
    assert watch_digest.run(day.replace(hour=18,minute=17))['waiting_for_today']==1
    assert watch_digest.run(day)['messages_sent']==1
    assert '舊行情／待更新' in visible_text(sent.call_args.args[2][0])
    state[sent.call_args.args[1]]={'messages':[{'sent':True}]}
    assert watch_digest.run(day)['already_sent']==1
    assert sent.call_count==1


def test_api_watch_and_line_cancellation_reach_scheduled_digest(monkeypatch, taiwan_market):
    from fastapi.testclient import TestClient
    from app.api.server import app
    from app.channels import commands
    from app.services.freshness import local_now
    from tests.test_api import A
    from tests.test_stock_identity import CATALOGS

    monkeypatch.setattr('app.services.watchlist.load_catalogs', lambda read: CATALOGS)
    monkeypatch.setattr(watch_digest, 'is_session', lambda day: True)
    monkeypatch.setattr(watch_digest, 'quota', lambda: 10)
    delivery = Mock(return_value=9)
    monkeypatch.setattr(watch_digest, 'deliver', delivery)
    with TestClient(app) as client:
        assert client.post('/watchlist', headers=A, json={'symbol': '6488.TW'}).json()['symbol'] == '6488.TWO'
        assert client.post('/notifications', headers=A, json={'enabled': True}).status_code == 200
        now = local_now().replace(hour=20, minute=0)
        assert watch_digest.run(now)['messages_sent'] == 1
        assert {'6488.TWO', '行情不足'} <= set(visible_text(delivery.call_args.args[2][0]).split('\n'))
        assert commands.handle('Ualice', '取消追蹤6488') == '已取消追蹤 6488／上櫃'
        assert watch_digest.run(now)['empty_watchlists'] == 1
        delivery.assert_called_once()


def test_dated_official_close_replaces_an_older_quote_and_measures_the_change():
    from datetime import date
    day = date(2026, 12, 24)
    store = {'recommendations:prices:TW:2026-12-24': {
        '2330': {'date': '2026-12-24', 'close': 110.0, 'name': '台積電'},
        '_meta': {'complete': False, 'source': 'TWSE_MI_INDEX'}}}
    rows = {'2330.TW': {'symbol': '2330.TW', 'price': 100.0, 'date': '2026-12-23', 'name': '台積電',
                        'currency': 'TWD', 'data_status': 'stale', 'rating': {'grade': 'B'},
                        'history': [{'date': '2026-12-22', 'close': 99.0}, {'date': '2026-12-23', 'close': 100.0}]},
            '2317.TW': {'symbol': '2317.TW', 'price': 50.0, 'date': '2026-12-23', 'history': []},
            '6488.TWO': {'symbol': '6488.TWO', 'price': 70.0, 'date': '2026-12-24', 'history': []}}
    reads = []
    out = watch_digest.with_dated_closes(rows, list(rows), day, previous='2026-12-23',
                                         read=lambda k, d=None: reads.append(k) or store.get(k, d))
    assert out['2330.TW']['price'] == 110.0 and out['2330.TW']['date'] == '2026-12-24'
    assert out['2330.TW']['data_status'] is None and out['2330.TW']['rating'] == {'grade': 'B'}
    assert out['2317.TW'] == rows['2317.TW']          # Not in the dated report: unchanged, still labelled old.
    assert out['6488.TWO'] == rows['6488.TWO']        # Already today's: no read for its market.
    assert reads == ['recommendations:prices:TW:2026-12-24']
    (fact,) = watch_digest.facts('u', day, ['2330.TW'], out)
    assert fact['change'] == '+10.00%' and fact['age_note'] == ''
    assert fact['grade_text'].endswith('（評等依 2026-12-23 資料）')
    assert not watch_digest.stale_taiwan(out, ['2330.TW'], day)
    assert watch_digest.stale_taiwan(out, ['2317.TW'], day)


def test_dated_close_after_a_skipped_session_shows_no_change():
    from datetime import date
    day = date(2026, 12, 24)
    store = {'recommendations:prices:TW:2026-12-24': {'2330': {'date': '2026-12-24', 'close': 110.0}}}
    rows = {'2330.TW': {'symbol': '2330.TW', 'price': 100.0, 'date': '2026-12-22', 'name': 'x',
                        'history': [{'date': '2026-12-22', 'close': 100.0}]}}
    out = watch_digest.with_dated_closes(rows, ['2330.TW'], day, previous='2026-12-23',
                                         read=lambda k, d=None: store.get(k, d))
    (fact,) = watch_digest.facts('u', day, ['2330.TW'], out)
    assert fact['price'] == 110.0 and fact['change'] == '漲跌幅無資料'


def test_wrong_date_rows_in_the_dated_report_are_ignored():
    from datetime import date
    day = date(2026, 12, 24)
    store = {'recommendations:prices:TW:2026-12-24': {'2330': {'date': '2026-12-23', 'close': 110.0}}}
    rows = {'2330.TW': {'symbol': '2330.TW', 'price': 100.0, 'date': '2026-12-23', 'history': []}}
    out = watch_digest.with_dated_closes(rows, ['2330.TW'], day, previous='2026-12-23',
                                         read=lambda k, d=None: store.get(k, d))
    assert out == rows


def test_card_carries_the_rating_date_note():
    f = {'missing': False, 'name': 'n', 'symbol': '2330.TW', 'currency': 'TWD', 'price': 1.0, 'change': '+1.00%',
         'grade': 'B', 'grade_text': 'B（評等依 2026-12-23 資料）', 'date': '2026-12-24', 'age_note': '',
         'rating_note': '（評等依 2026-12-23 資料）'}
    import json
    assert '評等依 2026-12-23 資料' in json.dumps(watch_digest.card(f), ensure_ascii=False)


def test_report_waits_for_todays_close_until_2000():
    assert watch_digest.WAIT_UNTIL == (20, 0)


def test_waiting_reasons_are_counts_by_cause():
    from datetime import date
    day = date(2026, 12, 28)
    store = {'recommendations:prices:TW:2026-12-28': {'2330': {'date': '2026-12-28', 'close': 1.0}}}
    rows = {'2317.TW': {'price': 5.0, 'date': '2026-12-26'},
            '2454.TW': {'price': None, 'date': ''},
            '6488.TWO': {'price': 7.0, 'date': '2026-12-26'},
            '2330.TW': {'price': 1.0, 'date': '2026-12-28'}}
    symbols = ['2317.TW', '2454.TW', '6488.TWO', '2330.TW', '1101.TW', 'AAPL']
    reads = []
    def read(k, d=None):
        reads.append(k)
        return store.get(k, d)
    out = watch_digest.waiting_reasons(rows, symbols, day, read=read)
    assert out == {'not_in_dated_report_TW': 1, 'no_price': 1, 'dated_report_missing_TWO': 1, 'no_quote': 1}
    # The overlay's cache is reused: no second read of a market's report.
    shared = {'TW': {'2330': {'date': '2026-12-28', 'close': 1.0}, '2317': {'date': '2026-12-28', 'close': 0.0}}, 'TWO': {}}
    reads.clear()
    rows['2317.TW'] = {'price': 5.0, 'date': '2026-12-26'}
    rows['1301.TW'] = {'price': 5.0, 'date': '2026-12-30'}
    out = watch_digest.waiting_reasons(rows, symbols + ['1301.TW'], day, read=read, reports=shared)
    assert reads == [] and out['future_quote_date'] == 1 and out['dated_close_unusable_TW'] == 1
