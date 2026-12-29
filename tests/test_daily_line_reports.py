from app.services.line_cards import visible_text
from datetime import datetime
from app.services.freshness import TAIPEI
from jobs import recommend, watch_digest


def test_catch_up_only_within_current_slot(monkeypatch):
    monkeypatch.setattr(recommend, 'init_db', lambda: None)
    monkeypatch.setattr(recommend, 'is_session', lambda day: False)
    now = datetime(2026, 11, 25, 15, 0, tzinfo=TAIPEI)
    assert recommend.run('morning', False, now)['status'] == 'outside_send_window'
    assert recommend.run('morning', False, now, catch_up=True)['status'] == 'closed'
    assert recommend.run('evening', False, now, catch_up=True)['status'] == 'outside_send_window'
    now = now.replace(hour=23)
    assert recommend.run('morning', False, now, catch_up=True)['status'] == 'closed'
    assert recommend.run('evening', False, now, catch_up=True)['status'] == 'closed'


def test_watch_report_includes_prices_changes_and_missing(monkeypatch):
    monkeypatch.setattr(watch_digest.assistant, 'personal_ratings', lambda user: [
        {'symbol': '2412.TW', 'name': '中華電', 'currency': 'TWD',
         'price': 105, 'date': '2026-11-25', 'rating': {'grade': '觀望'},
         'history': [{'date': '2026-11-24', 'close': 100},
                     {'date': '2026-11-25', 'close': 105}]}
    ])
    message = watch_digest.report('user', '2026-11-25', ['2412.TW', '2330.TW'])
    assert '105.00' in message
    assert '+5.00%' in message
    assert '觀望' in message
    assert '2330.TW｜行情不足' in message


def test_watch_digest_waits_until_evening_slot_then_sends_labeled_fallback(monkeypatch):
    from contextlib import nullcontext

    monkeypatch.setattr(watch_digest, 'init_db', lambda: None)
    monkeypatch.setattr(watch_digest, 'is_session', lambda day: True)
    monkeypatch.setattr(watch_digest, 'leased', lambda *args: nullcontext(True))
    monkeypatch.setattr(watch_digest, 'subscribed', lambda: ['user'])
    monkeypatch.setattr(watch_digest, 'can_use_personal', lambda user: True)
    monkeypatch.setattr(watch_digest.assistant, 'preferences', lambda user: {'daily_brief': True})
    monkeypatch.setattr(watch_digest, 'get', lambda key: None)
    monkeypatch.setattr(watch_digest, 'watches', lambda user: ['2412.TW'])
    monkeypatch.setattr(watch_digest, 'quota', lambda: 100)
    monkeypatch.setattr(watch_digest.assistant, 'personal_ratings', lambda user: [
        {'symbol': '2412.TW', 'name': '中華電', 'currency': 'TWD',
         'price': 105, 'date': '2026-11-24', 'rating': {'grade': '觀望'}}
    ])
    messages = []
    def deliver(user, key, texts, dry_run, remaining):
        messages.extend(texts)
        return remaining - len(texts)
    monkeypatch.setattr(watch_digest, 'deliver', deliver)
    now = datetime(2026, 11, 25, 18, 16, tzinfo=TAIPEI)
    assert watch_digest.run(now)['status'] == 'outside_send_window'
    assert messages == []
    # Before 20:00 an old Taiwan quote holds the report back (Daily may still be running).
    held = watch_digest.run(now.replace(hour=18, minute=40))
    assert held['waiting_for_today'] == 1 and held['messages_sent'] == 0 and messages == []
    assert held['waiting_reasons'] and all(type(v) is int and not any(c.isdigit() for c in k.replace('TWO', '').replace('TW', '')) for k, v in held['waiting_reasons'].items())
    assert watch_digest.run(now.replace(hour=19, minute=59))['waiting_for_today'] == 1
    assert watch_digest.run(now.replace(hour=20, minute=0))['messages_sent'] == 1  # 20:00: sent as is.
    messages.clear()
    result = watch_digest.run(now.replace(hour=23))
    assert result['messages_sent'] == 1 and result['waiting_for_today'] == 0
    assert '舊行情／待更新' in visible_text(messages[0])


def test_tpex_eps_registered_in_replenishment(monkeypatch):
    from jobs import refresh_data, refresh_step, refresh_tpex_eps

    monkeypatch.setattr(refresh_tpex_eps, 'run', lambda: {'state': 'updated', 'year': 2023})
    assert 'tpex_eps' in refresh_data.STEPS
    assert refresh_step.run('tpex_eps') == {'state': 'updated', 'year': 2023}


def test_watch_digest_sends_at_once_when_todays_quotes_are_in():
    assert not watch_digest.stale_taiwan({'2412.TW': {'date': '2026-11-25'}}, ['2412.TW', 'AAPL'], '2026-11-25')
    assert watch_digest.stale_taiwan({'2412.TW': {'date': '2026-11-24'}}, ['2412.TW'], '2026-11-25')
    assert watch_digest.stale_taiwan({}, ['6488.TWO'], '2026-11-25')
    assert not watch_digest.stale_taiwan({}, ['AAPL'], '2026-11-25')
