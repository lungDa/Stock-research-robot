from dataclasses import replace
from datetime import timedelta, datetime

from fastapi.testclient import TestClient
import pytest

from app.api.server import app
from app.channels import commands, line
from app.db import get
from app.services import price_alerts as alerts
from app.services.freshness import TAIPEI
from app.services.watchlist import add
from tests.test_api import signed

NOW = datetime(2026, 12, 4, 10, 30, tzinfo=TAIPEI)
RULE = {"upper":"1000", "lower":"950", "updated_at":(NOW-timedelta(minutes=1)).isoformat()}
EARLY = alerts.Quote("2330.TW", "975", NOW-timedelta(seconds=5), "yuanta_spark", True)
KEY = "recommendations:calendar:2026"


def calendar(key, default):
    if key == KEY:
        return {"year": 2026, "closed": [], "opened": []}
    return default


def test_private_settings_survive_requests_and_keep_other_limit():
    add('Ualice', '2330')
    assert '已儲存' in commands.respond('Ualice', '股價提醒 ２３３０ 上限 １０００ 下限 ９５０')['text']
    assert '已儲存' in commands.respond('Ualice', '股價提醒2330 上限 1010')['text']
    text = commands.respond('Ualice','查股價提醒 2330')['text']
    assert '上限 1010｜下限 950' in text and '不會推播' in text
    assert '1010' not in commands.respond('Ubob','查股價提醒')['text']
    saved = get('price_alerts:settings:Ualice')['2330.TW']
    assert saved['upper']=='1010' and datetime.fromisoformat(saved['updated_at']).utcoffset() is not None
    assert '已更新' in commands.respond('Ualice','股價提醒 2330 取消上限')['text']
    assert '下限 950' in commands.respond('Ualice','查股價提醒 2330')['text']
    assert '已更新' in commands.respond('Ualice','股價提醒 2330 取消')['text']
    assert get('price_alerts:settings:Ualice') == {}


@pytest.mark.parametrize("text", ["股價提醒 2330 上限 0", "股價提醒 2330 上限 100.005",
                                  "股價提醒 2330 上限 90 下限 100",
                                  "股價提醒 2330 上限 100 上限 105"])
def test_invalid_input_creates_no_setting(text):
    add('Ualice', '2330')
    assert '已儲存' not in commands.respond('Ualice',text)['text']
    assert get('price_alerts:settings:Ualice') is None


def test_must_follow_stock_before_saving():
    assert '請先追蹤' in commands.respond('Ualice','股價提醒 2330 上限 1000')['text']
    assert get('price_alerts:settings:Ualice') is None


def test_group_only_accepts_alert_commands_and_keeps_settings_private(monkeypatch):
    add('Ualice','2330')
    replies=[]
    monkeypatch.setattr(line,'reply',lambda token,payload: replies.append((token,payload)))
    messages = [('Ualice','股價提醒 2330 上限 1000'),('Ualice','查股價提醒'),
                ('Ubob','股價提醒 2330 下限 950'),('Uunknown','股價提醒 2330 上限 2000'),
                ('Ualice','我的清單'),(None,'股價提醒 2330 下限 950')]
    events=[]
    for i,(user,text) in enumerate(messages):
        src={'type':'group','groupId':'mock-group'}
        if user:src['userId']=user
        events.append({'type':'message','webhookEventId':f'alert-group-{i}','replyToken':f'p{i}',
                       'source':src,'message':{'type':'text','text':text}})
    body,headers=signed({'events':events})
    with TestClient(app) as c:
        assert c.post('/line/webhook',content=body,headers=headers).status_code==200
        assert c.post('/line/webhook',content=body,headers=headers).status_code==200
    assert [key for key,_ in replies]==['p0','p1','p2','p3']
    assert [msg for _,msg in replies]==[
        '已儲存個人設定，請私訊查詢。','請私訊股海燈塔查看提醒設定。',
        '未完成設定，請私訊確認格式與追蹤狀態。','請先私訊股海燈塔並完成 LINE 綁定。'
    ]
    assert get('price_alerts:settings:Ualice')['2330.TW']['upper']=='1000'
    assert get('price_alerts:settings:Ubob') is None and get('price_alerts:settings:Uunknown') is None


@pytest.mark.parametrize(("second","expected"), [("1000","upper"),("950","lower"),("975",None)])
def test_crossing_inclusive_and_directional(second,expected):
    newer=replace(EARLY,price=second,exchange_at=NOW)
    assert alerts.evaluate_crossing(RULE,EARLY,newer,now=NOW,read=calendar)==expected


def test_no_repeat_if_quote_remains_beyond_threshold():
    above=replace(EARLY,price="1001")
    assert alerts.evaluate_crossing(RULE,above,replace(above,price="1010",exchange_at=NOW),
                                    now=NOW,read=calendar) is None


@pytest.mark.parametrize("prefs", [
    {"realtime_verified": False}, {"source":"daily_cache"}, {"symbol":"2303.TW"},
    {"exchange_at":NOW+timedelta(seconds=1)}, {"exchange_at":NOW.replace(tzinfo=None)},
    {"exchange_at":NOW-timedelta(seconds=45)}
])
def test_rejects_unverified_stale_unordered_future_or_other_quotes(prefs):
    quote=replace(EARLY,**{"price":"1001","exchange_at":NOW,**prefs})
    assert alerts.evaluate_crossing(RULE,EARLY,quote,now=NOW,read=calendar) is None


def test_no_signal_on_missing_calendar_close_or_rule_update():
    newer=replace(EARLY,price='1001',exchange_at=NOW)
    assert alerts.evaluate_crossing(RULE,EARLY,newer,now=NOW,read=lambda k,d:d) is None
    assert alerts.evaluate_crossing({**RULE,'updated_at':NOW.isoformat()},EARLY,newer,now=NOW,read=calendar) is None
    close=NOW.replace(hour=13,minute=31)
    assert alerts.evaluate_crossing(RULE,replace(EARLY,exchange_at=close-timedelta(seconds=5)),
                                    replace(newer,exchange_at=close),now=close,read=calendar) is None


def test_alert_reply_says_live_only_for_the_owner(monkeypatch):
    from app.channels import commands
    monkeypatch.setenv('TRADE_OWNER_LINE_ID', 'Uowner')
    assert commands._alert_note('Uowner') == commands._ALERT_LIVE
    assert commands._alert_note('Ualice') == commands._ALERT_PAUSED
