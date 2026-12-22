from app.services.line_cards import visible_text
from datetime import datetime
from contextlib import nullcontext
from unittest.mock import Mock
from app.services.freshness import TAIPEI
from jobs import watch_digest

def test_evening_watch_report_sends_stale_data_with_label_and_deduplicates(monkeypatch):
    day=datetime(2026,11,25,19,10,tzinfo=TAIPEI)   # From 19:10 stale quotes no longer hold it back.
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
        now = local_now().replace(hour=19, minute=10)
        assert watch_digest.run(now)['messages_sent'] == 1
        assert {'6488.TWO', '行情不足'} <= set(visible_text(delivery.call_args.args[2][0]).split('\n'))
        assert commands.handle('Ualice', '取消追蹤6488') == '已取消追蹤 6488／上櫃'
        assert watch_digest.run(now)['empty_watchlists'] == 1
        delivery.assert_called_once()
