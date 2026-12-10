"""LINE push texts carry data only: no usage hints, rule explanations or disclaimers."""
from app.services import assistant
from app.services.defensive_notifications import message as defensive_message
from jobs import notify
from jobs.watch_digest import report

BANNED = ('規則：', '非報酬預測', '非未來報酬', '研究用', '詳細條件', 'Streamlit', '可說「',
          '此提醒', '可直接說', '不湊名額', '已套用', '快取收盤價為準', '非即時')


def clean(text):
    return not any(word in text for word in BANNED)


def test_signal_message_keeps_data_without_notes():
    d = {'name': '台積電', 'symbol': '2330.TW', 'date': '2026-12-09', 'currency': 'TWD', 'price': 1000.0,
         'rating': {'grade': '買', 'score': 80, 'coverage': 90,
                    'checks': [{'label': 'ROE', 'passed': None}, {'label': 'EPS', 'passed': True}]}}
    text = notify.message(d, '觀望')
    assert clean(text) and not text.endswith('\n')
    assert '觀望 → 買' in text and '行情日 2026-12-09' in text and '缺資料：ROE' in text
    d['rating']['checks'] = []
    assert notify.message(d, '觀望').endswith('完整度 90%')


def test_watch_digest_has_no_header_or_footer_notes():
    rows = {'2330.TW': {'symbol': '2330.TW', 'name': '台積電', 'price': 1000.0, 'currency': 'TWD',
                        'date': '2026-12-09', 'history': [], 'rating': {'grade': '買'}}}
    text = report('U', '2026-12-09', ['2330.TW'], rows)
    lines = text.split('\n')
    assert clean(text) and lines[0] == '股海燈塔｜每日追蹤報告 2026-12-09' and len(lines) == 2


def test_defensive_ranking_title_without_method_note():
    text = defensive_message('first', 3, '2026-12-09T10:00:00+08:00', [{'symbol': '2330.TW', 'score': 0.12}])
    assert clean(text) and '近 1 年五基準綜合榜' in text and '1. 2330.TW｜12.0%' in text


def test_scheduled_brief_drops_notes_but_interactive_reply_keeps_them(monkeypatch):
    monkeypatch.setattr(assistant, 'watches', lambda user: ['2330.TW', '2412.TW'])
    rows = [{'name': '台積電', 'symbol': '2330.TW', 'date': '2026-12-09',
             'rating': {'grade': '資料不足', 'coverage': 50, 'checks': []}}]
    monkeypatch.setattr(assistant, 'personal_ratings', lambda user: [dict(r) for r in rows])
    pushed = assistant.summary('U', notes=False)
    assert clean(pushed) and '1檔尚缺部分資料' in pushed and '另有1檔尚未建立行情快取' in pushed
    assert '非未來報酬預測' in assistant.summary('U')
    monkeypatch.setattr(assistant, 'personal_ratings', lambda user: [])
    assert assistant.summary('U', notes=False) == '已追蹤2檔，還沒有行情快取。'
    assert '下一次排程' in assistant.summary('U')


def test_admin_login_alert_drops_rule_note_keeps_security_action(monkeypatch):
    import app.day_trader.login_alerts as alerts
    source = open(alerts.__file__, encoding='utf-8').read()
    assert '每次新的登入工作階段都會提醒' not in source and '撤銷可疑工作階段' in source
