"""Concise LINE text only; no changes to command routing, permissions or scheduled text."""
from datetime import datetime
from fastapi.testclient import TestClient

from app.api.server import app
from app.channels import commands, line
from app.services import assistant
from app.services.freshness import TAIPEI
from app.services import market_recommendations
from app.services.watchlist import subscribed, watches
from tests.test_api import signed

NOW = datetime(2026, 12, 4, 18, 31, tzinfo=TAIPEI)
QUOTE = dict(name='台積電', symbol='2330.TW', date='2026-12-04', currency='TWD',
             price=100, rating={'grade':'觀望', 'coverage':80},
             adjustment_status='verified', freshness={'state':'current'})


def test_signed_webhook_emits_short_quote_and_keeps_quick_actions(monkeypatch):
    replies = []
    monkeypatch.setattr(line, 'reply', lambda token, body: replies.append((token, body)))
    monkeypatch.setattr(commands, 'cached_quote', lambda symbol: QUOTE if symbol == '2330.TW' else None)
    monkeypatch.setattr(commands, 'rated', lambda data, user: data)
    monkeypatch.setattr(commands, 'local_now', lambda: NOW)
    body, headers = signed({'events':[{'type':'message', 'webhookEventId':'short-quote',
        'replyToken':'local', 'source':{'type':'user', 'userId':'Ualice'},
        'message':{'type':'text','text':'2330'}}]})
    with TestClient(app) as client:
        assert client.post('/line/webhook', content=body, headers=headers).status_code == 200
    (token, reply), = replies
    assert token == 'local' and reply['type']=='text'
    assert reply['text'].splitlines() == [
        '台積電（2330／上市）', '行情日 2026-12-04｜TWD 100.00（非即時）',
        '規則分級 觀望｜完整度 80%',
    ]
    assert reply['quickReply']['items']


def test_stale_quote_retains_expected_date_and_adjustment_warning(monkeypatch):
    monkeypatch.setattr(commands, 'local_now', lambda: NOW)
    quote = {**QUOTE, 'date':'2026-12-03','data_status':'stale', 'adjustment_status':'partial',
             'freshness':{'state':'outdated','expected_date':'2026-12-04'}}
    text = commands.format_quote(quote)
    assert '舊快取。應有行情日：2026-12-04' in text
    assert '行情日 2026-12-03' in text and '還原均線未核對' in text
    assert len(text) < 140
    missing = commands.format_quote({**quote,'price':None,'date':'', 'data_status':'fundamentals_only'})
    assert '僅年度財報，暫無行情' in missing and 'TWD' not in missing


def test_watch_and_notification_short_text_preserve_existing_actions():
    assert commands.handle('Ualice','追蹤2330') == '已追蹤 2330／上市'
    assert watches('Ualice') == ['2330.TW'] and not watches('Ubob')
    assert commands.handle('Ualice','通知開啟') == '已開啟追蹤通知。'
    assert 'Ualice' in subscribed()
    assert '11:30、19:30' in commands.handle('Ualice','排名通知開啟')
    assert market_recommendations.preferences('Ualice')['enabled']
    assert commands.handle('Ualice','通知關閉') == '已關閉追蹤與排名通知。'
    assert 'Ualice' not in subscribed() and not market_recommendations.preferences('Ualice')['enabled']


def test_only_chat_gets_compact_summary(monkeypatch):
    monkeypatch.setattr(assistant, 'watches', lambda user: ['2330.TW'])
    monkeypatch.setattr(assistant, 'personal_ratings', lambda user: [QUOTE])
    interactive = commands.handle('Ualice','我的分級')
    scheduled = assistant.summary('Ualice')
    assert interactive == '追蹤重點（非即時）\n台積電｜2330／上市｜觀望｜2026-12-04'
    assert '完整度80%' in scheduled and '非未來報酬預測' in scheduled
    assert len(interactive) < len(scheduled)
