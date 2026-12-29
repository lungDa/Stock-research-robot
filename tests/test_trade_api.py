import json
import threading
from decimal import Decimal
import time
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.api import trade
from app.api.server import app
from app.config import settings
from app.db import get, put

LIVE = trade.live_quote
OFFICIAL_ROWS = trade.official_range_rows

OWNER = 'U' + 'a' * 32
OTHER = 'U' + 'b' * 32
PIN = '246810'
TODAY = date(2026, 12, 15)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, 'login_channel_id', '12345')
    monkeypatch.setenv('LIFF_ID', '1234567890-AbCdEfGh')
    monkeypatch.setenv('TRADE_OWNER_LINE_ID', OWNER)
    monkeypatch.setenv('TRADE_PIN_HASH', trade.hash_pin(PIN, iterations=1000))
    monkeypatch.setenv('SPARK_MAX_NOTIONAL_PER_ORDER', '3000000')
    import app.services.research as research
    put('recommendations:calendar:2026', {'year': 2026, 'closed': ['2026-12-25'], 'opened': []})
    quotes = {'2330.TW': {'name': '台積電', 'price': 960.0, 'date': '2026-12-15',
                          'history': [{'date': '2026-12-12', 'close': 940.0}, {'date': '2026-12-14', 'close': 950.0},
                                      {'date': '2026-12-15', 'close': 960.0}]}}
    monkeypatch.setattr(research, 'cached_quote', lambda s: quotes.get(s))
    monkeypatch.setattr(research, 'research', lambda s, refresh=False: quotes.get(s) or (_ for _ in ()).throw(KeyError(s)))
    monkeypatch.setattr(trade, 'live_quote', lambda code, market: None)
    monkeypatch.setattr(trade, '_spawn', lambda target, *args: target(*args))  # Run the official worker inline.
    monkeypatch.setattr(trade, 'official_range_rows', lambda *a, **k: [])
    clock = {'now': datetime(2026, 12, 15, 10, 0)}
    monkeypatch.setattr(trade, 'local_now', lambda: clock['now'])
    with TestClient(app) as c:
        c.quotes, c.clock = quotes, clock
        yield c


def profile(sub=OWNER, **kw):
    base = {'iss': 'https://access.line.me', 'aud': '12345', 'exp': time.time() + 60, 'sub': sub}
    base.update(kw)
    return base


def login(client, monkeypatch, prof=None):
    monkeypatch.setattr(trade, 'verify_line_id_token', lambda token: prof or profile())
    r = client.post('/trade/session', json={'id_token': 'x' * 40})
    assert r.status_code == 200, r.text
    return {'Authorization': 'Bearer ' + r.json()['session']}


FORM = {'symbol': '2330', 'buy_price': '940', 'sell_price': '990', 'quantity_mode': 'shares', 'quantity': '2350',
        'execution': 'save_only'}
LIVE_FORM = {**FORM, 'execution': 'live_v1', 'buy_rule': 'until_filled'}


def test_not_configured_is_closed(monkeypatch):
    monkeypatch.delenv('LIFF_ID', raising=False)
    with TestClient(app) as c:
        assert c.get('/trade/form').status_code == 503
        assert c.post('/trade/session', json={'id_token': 'x' * 40}).status_code == 503


@pytest.mark.parametrize('prof', [profile(sub=OTHER), profile(aud='999'), profile(iss='https://evil'),
                                  profile(exp=time.time() - 1)])
def test_only_owner_with_valid_token(client, monkeypatch, prof):
    monkeypatch.setattr(trade, 'verify_line_id_token', lambda token: prof)
    assert client.post('/trade/session', json={'id_token': 'x' * 40}).status_code == 403


def test_line_failure_and_bad_body(client, monkeypatch):
    def boom(token):
        raise RuntimeError('network')
    monkeypatch.setattr(trade, 'verify_line_id_token', boom)
    assert client.post('/trade/session', json={'id_token': 'x' * 40}).status_code == 502
    assert client.post('/trade/session', content=b'id_token=x', headers={'Content-Type': 'text/plain'}).status_code == 415


def test_quote_needs_session_and_shows_band(client, monkeypatch):
    assert client.get('/trade/quote/2330').status_code == 401
    headers = login(client, monkeypatch)
    q = client.get('/trade/quote/2330', headers=headers).json()
    assert q['price'] == 960.0 and q['reference_close'] == '950.00' and q['band'] == ['855.00', '1045.00']
    assert q['realtime'] is False
    assert client.get('/trade/quote/030001', headers=headers).status_code == 400
    assert client.get('/trade/quote/9999', headers=headers).status_code == 404


def test_preview_and_intent_flow(client, monkeypatch):
    headers = login(client, monkeypatch)
    r = client.post('/trade/preview', headers=headers, json=FORM)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body['intent']['legs'] == [{'board': 'regular', 'shares': 2000}, {'board': 'odd', 'shares': 350}]
    r = client.post('/trade/intents', headers=headers, json={'confirm': body['confirm'], 'pin': PIN})
    assert r.status_code == 200 and r.json()['status'] == 'pending_review'
    assert r.json()['sent_to_broker'] is False  # Nothing sends intents to Yuanta yet.
    stored = get('trade:intent:' + r.json()['id'])
    assert stored['intent']['shares'] == 2350 and stored['owner'] == OWNER
    again = client.post('/trade/intents', headers=headers, json={'confirm': body['confirm'], 'pin': PIN})
    assert again.json()['id'] == r.json()['id']  # Same confirmation is idempotent, no second intent.
    assert again.json()['sent_to_broker'] is False
    bad = client.post('/trade/preview', headers=headers, json={**FORM, 'buy_price': '940.5'})
    assert bad.status_code == 422 and bad.json()['detail'] == 'off_tick_grid'


def test_pin_lockout(client, monkeypatch):
    headers = login(client, monkeypatch)
    confirm = client.post('/trade/preview', headers=headers, json=FORM).json()['confirm']
    for _ in range(trade.PIN_FAILURES):
        assert client.post('/trade/intents', headers=headers, json={'confirm': confirm, 'pin': '000000'}).status_code == 403
    assert client.post('/trade/intents', headers=headers, json={'confirm': confirm, 'pin': PIN}).status_code == 429


def test_pin_rolling_window(client, monkeypatch):
    headers = login(client, monkeypatch)
    confirm = client.post('/trade/preview', headers=headers, json=FORM).json()['confirm']
    real = time.time
    for _ in range(trade.PIN_FAILURES):
        client.post('/trade/intents', headers=headers, json={'confirm': confirm, 'pin': '000000'})
    # A fixed 15-minute bucket would reset here; the rolling window does not.
    monkeypatch.setattr(time, 'time', lambda: real() + trade.PIN_WINDOW - 5)  # Same module app.db uses.
    assert trade.reserve_pin_attempt(OWNER) is None
    monkeypatch.setattr(time, 'time', lambda: real() + trade.PIN_WINDOW + 1)
    assert trade.reserve_pin_attempt(OWNER) is not None


def test_correct_pin_frees_its_slot(client, monkeypatch):
    headers = login(client, monkeypatch)
    for _ in range(trade.PIN_FAILURES + 2):
        confirm = client.post('/trade/preview', headers=headers, json=FORM).json()['confirm']
        assert client.post('/trade/intents', headers=headers, json={'confirm': confirm, 'pin': PIN}).status_code == 200


def test_parallel_pin_guesses_cannot_pass_limit(client, monkeypatch):
    slow = trade.pin_matches

    def slow_match(pin, stored):
        time.sleep(0.05)
        return slow(pin, stored)
    monkeypatch.setattr(trade, 'pin_matches', slow_match)
    results = []

    def guess():
        results.append(trade.reserve_pin_attempt(OWNER) is not None and not slow_match('000000', trade.config()['pin_hash']))
    threads = [threading.Thread(target=guess) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == trade.PIN_FAILURES


def test_reference_is_exact_previous_session(client, monkeypatch):
    headers = login(client, monkeypatch)
    # Monday 12-14 is the previous session for Tuesday 12-15, not Friday 12-12.
    assert client.get('/trade/quote/2330', headers=headers).json()['reference_close'] == '950.00'
    # After the close the order is for 12-16 and the reference is today's close.
    client.clock['now'] = datetime(2026, 12, 15, 14, 0)
    q = client.get('/trade/quote/2330', headers=headers).json()
    assert q['reference_close'] == '960.00'
    # A quote two sessions behind is rejected, not used.
    client.clock['now'] = datetime(2026, 12, 16, 14, 0)
    assert client.get('/trade/quote/2330', headers=headers).status_code == 503
    # Missing previous-session row in history is rejected.
    client.clock['now'] = datetime(2026, 12, 15, 10, 0)
    client.quotes['2330.TW']['history'] = [{'date': '2026-12-12', 'close': 940.0}]
    assert client.get('/trade/quote/2330', headers=headers).status_code == 503


def test_holiday_and_missing_calendar(client, monkeypatch):
    headers = login(client, monkeypatch)
    # 12-25 is closed: on 12-24 after the close the target is 12-28, reference 12-24.
    client.quotes['2330.TW'].update(date='2026-12-24', price=970.0)
    client.clock['now'] = datetime(2026, 12, 24, 15, 0)
    assert client.get('/trade/quote/2330', headers=headers).json()['reference_close'] == '970.00'
    put('recommendations:calendar:2026', {})
    assert client.get('/trade/quote/2330', headers=headers).status_code == 503


def test_session_rollover_invalidates_confirmation(client, monkeypatch):
    headers = login(client, monkeypatch)
    confirm = client.post('/trade/preview', headers=headers, json=FORM).json()['confirm']
    client.clock['now'] = datetime(2026, 12, 15, 13, 31)  # Target session moves to 12-16.
    r = client.post('/trade/intents', headers=headers, json={'confirm': confirm, 'pin': PIN})
    assert r.status_code == 410


def test_changed_reference_invalidates_confirmation(client, monkeypatch):
    headers = login(client, monkeypatch)
    confirm = client.post('/trade/preview', headers=headers, json=FORM).json()['confirm']
    client.quotes['2330.TW']['history'][1]['close'] = 951.0
    r = client.post('/trade/intents', headers=headers, json={'confirm': confirm, 'pin': PIN})
    assert r.status_code == 410


def test_sell_price_may_exceed_todays_band(client, monkeypatch):
    # Sells start on a later session (owner, 2026-12-16): the sell price is not tied to today's band.
    headers = login(client, monkeypatch)
    r = client.post('/trade/preview', headers=headers, json={**FORM, 'sell_price': '1050', 'quantity': '10'})
    assert r.status_code == 200 and r.json()['intent']['sell_price'] == '1050.00'


def test_session_rate_limit(client, monkeypatch):
    for _ in range(trade.SESSIONS_PER_MINUTE):
        login(client, monkeypatch)
    r = client.post('/trade/session', json={'id_token': 'x' * 40})
    assert r.status_code == 429


def test_expired_confirmation(client, monkeypatch):
    headers = login(client, monkeypatch)
    confirm = client.post('/trade/preview', headers=headers, json=FORM).json()['confirm']
    real = time.time
    monkeypatch.setattr(trade.time, 'time', lambda: real() + trade.CONFIRM_SECONDS + 1)
    r = client.post('/trade/intents', headers=headers, json={'confirm': confirm, 'pin': PIN})
    assert r.status_code == 410


def test_form_page_headers(client):
    r = client.get('/trade/form')
    assert r.status_code == 200 and '"1234567890-AbCdEfGh"' in r.text
    csp = r.headers['content-security-policy']
    assert "frame-ancestors 'none'" in csp and "base-uri 'none'" in csp and "form-action 'none'" in csp
    assert "'unsafe-inline'" not in csp.split('script-src')[1].split(';')[0]
    nonce = csp.split("'nonce-")[1].split("'")[0]
    assert r.text.count(f'nonce="{nonce}"') == 2 and '__NONCE__' not in r.text
    # Every form field resets the preview and PIN, and stale responses are dropped.
    assert 'resetPreview' in r.text and 'seq!==previewSeq' in r.text and 'seq!==quoteSeq' in r.text
    # No order step exists yet: the page must not read as if an order was placed.
    assert '還沒接上元大自動送單' in r.text and '確認儲存（不會送單）' in r.text and '確認送出' not in r.text
    assert '才送買單' not in r.text and '才送賣單' not in r.text and '先到先賣' not in r.text
    assert '待送出' not in r.text and '不會自動送單' in r.text and 'const LIVE=false' in r.text


def test_bad_liff_id_keeps_form_closed(client, monkeypatch):
    monkeypatch.setenv('LIFF_ID', '</script><script>alert(1)</script>')
    assert client.get('/trade/form').status_code == 503


def test_pin_hash_roundtrip():
    stored = trade.hash_pin('123456', iterations=1000)
    assert trade.pin_matches('123456', stored) and not trade.pin_matches('654321', stored)
    assert not trade.pin_matches('123456', 'garbage')


def test_line_order_command_only_for_owner(client, monkeypatch):
    from app.channels.commands import handle
    assert handle(OWNER, '下單') == '開啟下單卡片（測試階段：只儲存條件，不會送單）：https://liff.line.me/1234567890-AbCdEfGh'
    assert handle(OTHER, '下單') == '目前沒有開放下單。'
    monkeypatch.setenv('TRADE_LIVE_ORDERS', 'true')
    monkeypatch.setenv('TRADE_SIGNING_KEY', 's' * 40)
    monkeypatch.setenv('GITHUB_DISPATCH_TOKEN', 'token')
    assert handle(OWNER, '下單').startswith('開啟下單卡片（正式下單：確認後於指定交易日開盤後向元大送出委託）：https://liff.line.me/')


def year_rows(days=200, until=date(2026, 12, 14)):
    from datetime import timedelta
    rows = []
    for i in range(days):
        day = until - timedelta(days=i)
        rows.append({'stock_id': '2330', 'date': str(day), 'max': 1000 + (i == 30) * 100, 'min': 900 - (i == 60) * 50,
                     'close': 950})
    return rows


def test_year_range_on_card(client, monkeypatch):
    import app.providers.bounded_http as http
    calls = []

    def fake(url, params=None, **kw):
        calls.append(params)
        return {'status': 200, 'data': year_rows()}
    monkeypatch.setattr(http, 'fetch_json', fake)
    monkeypatch.setenv('FINMIND_TOKEN', 't')
    headers = login(client, monkeypatch)
    q = client.get('/trade/quote/2330', headers=headers).json()
    assert q['year_range']['high'] == '1100.00' and q['year_range']['high_date'] == '2026-11-14'
    assert q['year_range']['low'] == '850.00' and q['year_range']['low_date'] == '2026-10-15'
    assert calls[0]['start_date'] == '2025-12-15' and calls[0]['end_date'] == '2026-12-14'
    client.get('/trade/quote/2330', headers=headers)
    assert len(calls) == 1  # Cached for the session.


def test_year_range_unavailable(client, monkeypatch):
    import app.providers.bounded_http as http
    headers = login(client, monkeypatch)
    monkeypatch.delenv('FINMIND_TOKEN', raising=False)
    q = client.get('/trade/quote/2330', headers=headers).json()
    # No FinMind: the official fallback runs (inline here) and finds nothing.
    assert q['year_range'] is None and q['year_range_note'] == '第一次查這檔，正在用證交所/櫃買資料計算，算好會自動顯示'
    q = client.get('/trade/quote/2330', headers=headers).json()
    assert q['year_range_note'] == '證交所/櫃買資料暫時取不到'
    assert client.get('/trade/quote/2330', headers=headers).status_code == 200


def test_finmind_reasons(client, monkeypatch):
    import app.providers.bounded_http as http
    start, until = date(2025, 12, 15), date(2026, 12, 14)
    monkeypatch.setattr(http, 'fetch_json', lambda *a, **k: {'status': 200, 'data': year_rows(days=30)})
    assert trade._fetch_year_range('2330', start, until, 't')['reason'] == 'short'

    class Resp:
        status_code = 402

    def boom(*a, **k):
        err = RuntimeError('quota')
        err.response = Resp()
        raise err
    monkeypatch.setattr(http, 'fetch_json', boom)
    assert trade._fetch_year_range('2330', start, until, 't')['reason'] == 'http'


def test_finmind_failure_falls_back_to_official(client, monkeypatch):
    import app.providers.bounded_http as http
    monkeypatch.setenv('FINMIND_TOKEN', 't')
    calls = []

    def finmind(*a, **k):
        calls.append(1)
        return {'status': 402}
    monkeypatch.setattr(http, 'fetch_json', finmind)
    rows = [(r['date'], Decimal(str(r['max'])), Decimal(str(r['min']))) for r in year_rows()]
    monkeypatch.setattr(trade, 'official_range_rows', lambda *a, **k: rows)
    until = date(2026, 12, 14)
    assert trade.year_range('2330', until)['reason'] == 'official_pending'
    span = trade.year_range('2330', until)
    assert span['state'] == 'ok' and span['source'] == 'official' and span['high'] == '1100.00'
    assert len(calls) == 1  # FinMind is not retried once the official result exists.


def test_old_reasonless_failure_record_is_ignored(client, monkeypatch):
    monkeypatch.delenv('FINMIND_TOKEN', raising=False)
    put('trade:range:2330:2026-12-14', {'state': 'unavailable', 'retry_at': time.time() + 3600})
    assert trade.year_range('2330', date(2026, 12, 14))['reason'] == 'official_pending'


def test_official_rows_parse_both_markets():
    twse = {'fields': ['日期', '成交股數', '開盤價', '最高價', '最低價', '收盤價'],
            'data': [['115/12/14', '1,000', '950.00', '960.00', '940.00', '955.00'],
                     ['115/12/13', '0', '--', '--', '--', '--']]}
    tpex = {'tables': [{'fields': ['日 期', '成交仟股', '開盤', '最高', '最低', '收盤'],
                        'data': [['115/12/14', '10', '490', '495.5', '480', '491']]}]}
    start, until = date(2026, 12, 1), date(2026, 12, 14)
    tw = OFFICIAL_ROWS('2330', 'TW', start, until, request=lambda url, params: twse)
    assert tw == [('2026-12-14', Decimal('960.0'), Decimal('940.0'))]
    two = OFFICIAL_ROWS('6488', 'TWO', start, until, request=lambda url, params: tpex)
    assert two == [('2026-12-14', Decimal('495.5'), Decimal('480.0'))]


@pytest.mark.parametrize('field,value', [('quantity', '²'), ('sell_price', '1e40'), ('buy_price', '９４０'),
                                          ('quantity_mode', 'amount'), ('buy_price', '1' * 50)])
def test_odd_numbers_are_422(client, monkeypatch, field, value):
    headers = login(client, monkeypatch)
    form = {**FORM, field: value}
    if field == 'quantity_mode':
        form['quantity'] = '1e1000005'
    assert client.post('/trade/preview', headers=headers, json=form).status_code == 422


def test_cap_change_invalidates_confirmation(client, monkeypatch):
    headers = login(client, monkeypatch)
    confirm = client.post('/trade/preview', headers=headers, json=FORM).json()['confirm']
    monkeypatch.setenv('SPARK_MAX_NOTIONAL_PER_ORDER', '2500000')  # Order still fits the new cap.
    assert client.post('/trade/intents', headers=headers, json={'confirm': confirm, 'pin': PIN}).status_code == 410


def test_trigger_mode_recorded(client, monkeypatch):
    headers = login(client, monkeypatch)
    intent = client.post('/trade/preview', headers=headers, json=FORM).json()['intent']
    assert intent['mode'] == 'price_trigger' and intent['session'] == '2026-12-15'


def test_sell_side_must_fit_cap(client, monkeypatch):
    monkeypatch.setenv('SPARK_MAX_NOTIONAL_PER_ORDER', '50000')
    headers = login(client, monkeypatch)
    form = {**FORM, 'buy_price': '950', 'sell_price': '1045', 'quantity': '50'}
    r = client.post('/trade/preview', headers=headers, json=form)
    assert r.status_code == 422 and r.json()['detail'] == 'over_notional_per_order'


def test_intent_expires_at_target_session_close(client, monkeypatch):
    headers = login(client, monkeypatch)
    confirm = client.post('/trade/preview', headers=headers, json=FORM).json()['confirm']
    r = client.post('/trade/intents', headers=headers, json={'confirm': confirm, 'pin': PIN})
    stored = get('trade:intent:' + r.json()['id'])
    assert stored['expires_at'] == datetime(2026, 12, 15, 5, 30, tzinfo=__import__('datetime').timezone.utc).timestamp()


def test_year_range_fetch_is_single_flight(client, monkeypatch):
    from app.db import acquire_lease
    import app.providers.bounded_http as http
    monkeypatch.setenv('FINMIND_TOKEN', 't')
    monkeypatch.setattr(http, 'fetch_json', lambda *a, **k: pytest.fail('must not fetch while locked'))
    assert acquire_lease('trade:range:2330:2026-12-14:lock', 15)
    assert trade.year_range('2330', date(2026, 12, 14))['reason'] == 'busy'


def test_gain_pct_through_api(client, monkeypatch):
    headers = login(client, monkeypatch)
    r = client.post('/trade/preview', headers=headers, json={**FORM, 'sell_gain_pct': '2.5'})
    assert r.status_code == 200 and r.json()['intent']['sell_gain_pct'] == '2.50'
    ok = client.post('/trade/intents', headers=headers, json={'confirm': r.json()['confirm'], 'pin': PIN})
    assert get('trade:intent:' + ok.json()['id'])['intent']['sell_gain_pct'] == '2.50'
    assert 'id="gain"' in client.get('/trade/form').text


def test_gain_only_live_order_reaches_the_ledger(client, monkeypatch):
    from app.channels.commands import handle
    from app.trading import live_ledger
    monkeypatch.setenv('TRADE_LIVE_ORDERS', 'true')
    monkeypatch.setenv('TRADE_SIGNING_KEY', 's' * 40)
    monkeypatch.setenv('SPARK_MAX_SHARES_PER_ORDER', '1000')
    monkeypatch.setenv('GITHUB_DISPATCH_TOKEN', 't')
    monkeypatch.setattr(trade, 'wake_executor', lambda: None)
    headers = login(client, monkeypatch)
    form = {**LIVE_FORM, 'quantity': '10', 'sell_price': '', 'sell_gain_pct': '20', 'gain_only_text': True}
    old_page = {k: v for k, v in form.items() if k != 'gain_only_text'}
    assert client.post('/trade/preview', headers=headers, json=old_page).status_code == 409  # Its text shows 「null」.
    r = client.post('/trade/preview', headers=headers, json=form)
    assert r.status_code == 200, r.text
    assert r.json()['intent']['sell_price'] is None and r.json()['intent']['gain_target_at_buy'] == '1130.00'
    ok = client.post('/trade/intents', headers=headers, json={'confirm': r.json()['confirm'], 'pin': PIN})
    assert ok.status_code == 200 and ok.json()['execution_status'] == 'scheduled'
    row, = live_ledger.live_intents()
    assert json.loads(row.payload)['sell_price'] is None and live_ledger.intact(row)
    assert '買940.00 賣漲20.00% 10股' in handle(OWNER, '查單')
    both_empty = client.post('/trade/preview', headers=headers, json={**form, 'sell_gain_pct': ''})
    assert both_empty.status_code == 422 and both_empty.json()['detail'] == 'sell_target_missing'
    below = {**form, 'buy_price': '850'}
    assert client.post('/trade/preview', headers=headers, json=below).status_code == 409  # Page cannot say it waits.
    r = client.post('/trade/preview', headers=headers, json={**below, 'buy_waits_text': True})
    assert r.status_code == 200 and r.json()['intent']['buy_waits'] is True
    ok = client.post('/trade/intents', headers=headers, json={'confirm': r.json()['confirm'], 'pin': PIN})
    assert ok.json()['execution_status'] == 'scheduled' and len(live_ledger.live_intents()) == 2
    above = client.post('/trade/preview', headers=headers, json={**form, 'buy_price': '1050'})
    assert above.status_code == 422 and above.json()['detail'] == 'buy_above_band'


def test_null_gain_confirms(client, monkeypatch):
    headers = login(client, monkeypatch)
    r = client.post('/trade/preview', headers=headers, json={**FORM, 'sell_gain_pct': None})
    assert client.post('/trade/intents', headers=headers, json={'confirm': r.json()['confirm'], 'pin': PIN}).status_code == 200


def test_gain_above_cap_uses_sell_price_cap(client, monkeypatch):
    # 990 * 1000 fits 1,000,000; the 9% gain target (1025) * 1000 would not, but the OR fires at 990 first.
    monkeypatch.setenv('SPARK_MAX_NOTIONAL_PER_ORDER', '1000000')
    headers = login(client, monkeypatch)
    r = client.post('/trade/preview', headers=headers, json={**FORM, 'quantity': '1000', 'sell_gain_pct': '9'})
    assert r.status_code == 200 and r.json()['intent']['gain_target_at_buy'] == '1025.00'


def test_stale_cache_is_refreshed(client, monkeypatch):
    import app.services.research as research
    stale = {'name': '中華電', 'price': 120.0, 'date': '2026-12-11', 'history': []}
    fresh = {'name': '中華電', 'price': 121.0, 'date': '2026-12-14', 'history': []}
    calls = []
    monkeypatch.setattr(research, 'cached_quote', lambda s: stale if s == '2412.TW' else None)

    def refresh(s, refresh=False):
        calls.append((s, refresh))
        return fresh
    monkeypatch.setattr(research, 'research', refresh)
    headers = login(client, monkeypatch)
    q = client.get('/trade/quote/2412', headers=headers).json()
    assert q['reference_close'] == '121.00' and calls == [('2412.TW', True)]


def test_uncached_otc_symbol_found(client, monkeypatch):
    import app.services.research as research
    otc = {'name': '元太', 'price': 250.0, 'date': '2026-12-14', 'history': []}
    monkeypatch.setattr(research, 'cached_quote', lambda s: None)

    def refresh(s, refresh=False):
        if s != '8069.TWO':
            raise ValueError('not on this market')
        return otc
    monkeypatch.setattr(research, 'research', refresh)
    headers = login(client, monkeypatch)
    assert client.get('/trade/quote/8069', headers=headers).json()['reference_close'] == '250.00'


def test_refresh_failure_keeps_stale_as_503(client, monkeypatch):
    import app.services.research as research
    stale = {'name': '中華電', 'price': 120.0, 'date': '2026-12-11', 'history': []}
    monkeypatch.setattr(research, 'cached_quote', lambda s: stale if s == '2412.TW' else None)
    calls = []

    def refresh(s, refresh=False):
        calls.append(s)
        if s == '2412.TW':
            return stale  # research() hands back the old cache when the source fails.
        raise ValueError('not on this market')
    monkeypatch.setattr(research, 'research', refresh)
    headers = login(client, monkeypatch)
    assert client.get('/trade/quote/2412', headers=headers).status_code == 503
    assert calls == ['2412.TW', '2412.TWO']
    client.get('/trade/quote/2412', headers=headers)
    assert calls == ['2412.TW', '2412.TWO']  # Cooldown: no second upstream refresh within a minute.


def test_year_range_not_latest_and_status(client, monkeypatch):
    import app.providers.bounded_http as http
    start, until = date(2025, 12, 15), date(2026, 12, 14)
    monkeypatch.setattr(http, 'fetch_json', lambda *a, **k: {'status': 200, 'data': year_rows(until=date(2026, 12, 12))})
    assert trade._fetch_year_range('2330', start, until, 't')['reason'] == 'not_latest'
    monkeypatch.setattr(http, 'fetch_json', lambda *a, **k: {'status': 402, 'msg': 'quota'})
    assert trade._fetch_year_range('2317', start, until, 't')['reason'] == 'status'


def test_year_range_log_has_no_upstream_text(client, monkeypatch, caplog):
    import app.providers.bounded_http as http
    monkeypatch.setenv('FINMIND_TOKEN', 't')
    rows = year_rows(until=date(2026, 12, 12)) + [{'stock_id': '2330', 'date': '2026-12-13\nINJECTED', 'max': 1, 'min': 1}]
    monkeypatch.setattr(http, 'fetch_json', lambda *a, **k: {'status': 200, 'data': rows})
    with caplog.at_level('INFO', logger='uvicorn.error'):
        assert trade._fetch_year_range('2330', date(2025, 12, 15), date(2026, 12, 14), 't')['reason'] == 'not_latest'
    assert 'INJECTED' not in caplog.text and 'status=2026-12-12' in caplog.text


def test_live_quote_reads_spark_store(client, monkeypatch):
    from datetime import timezone
    from app.services import spark_live as sl
    monkeypatch.setattr(trade, 'live_quote', LIVE)
    now = datetime(2026, 12, 15, 10, 0, tzinfo=sl.TAIPEI)
    client.clock['now'] = now
    put(sl.QUOTE_PREFIX + '2330.TW', {'fetched_epoch': now.timestamp() - 5, 'quote_time': '2026-12-15T09:59:58+08:00',
                                       'last': '1045.00', 'bid': '1040.00', 'high': '1050.00', 'low': '1030.00'})
    assert trade.live_quote('2330', 'TW') == {'price': '1045.00', 'basis': 'last', 'time': '2026-12-15 09:59:58',
                                             'high': '1050.00', 'low': '1030.00', 'source': 'spark'}
    assert '2330.TW' in get(sl.WANT_KEY)
    client.clock['now'] = datetime(2026, 12, 15, 10, 1, tzinfo=sl.TAIPEI)
    assert trade.live_quote('2330', 'TW') is None  # Fetched over 30 s ago.


def test_quote_reports_live_state(client, monkeypatch):
    headers = login(client, monkeypatch)
    q = client.get('/trade/quote/2330', headers=headers).json()
    assert q['live'] is None and q['live_state'] == 'off' and q['live_note'] == '即時行情尚未設定'
    client.clock['now'] = datetime(2026, 12, 15, 15, 0)
    q = client.get('/trade/quote/2330', headers=headers).json()
    assert q['live_state'] == 'closed' and q['live_note'] is None


def test_quote_shows_live_and_version(client, monkeypatch):
    monkeypatch.setenv('RENDER_GIT_COMMIT', 'abcdef1234')
    monkeypatch.setattr(trade, 'live_quote', lambda code, market: {'price': '965.00', 'basis': 'last',
                                                                   'time': '2026-12-15 10:00:00', 'high': None, 'low': None})
    headers = login(client, monkeypatch)
    q = client.get('/trade/quote/2330', headers=headers).json()
    assert q['live']['price'] == '965.00' and q['version'] == 'abcdef1' and q['reference_close'] == '950.00'


def test_official_rows_refuse_bad_month_and_cache_finished_months(client):
    good = lambda first: {'fields': ['日期', '最高價', '最低價'],
                          'data': [[f'{first.year - 1911}/{first.month:02d}/02', '10', '9']]}
    seen = []

    def request(url, params):
        first = date(int(params['date'][:4]), int(params['date'][4:6]), 1)
        seen.append(first)
        return good(first)
    start, until = date(2025, 12, 15), date(2026, 12, 14)
    rows = OFFICIAL_ROWS('2330', 'TW', start, until, request=request)
    assert len(seen) == 13 and len(rows) == 12  # 2025-12-02 is before the window start.
    seen.clear()
    OFFICIAL_ROWS('2330', 'TW', start, until, request=request)
    assert seen == [date(2026, 12, 1)]  # Only the running month is fetched again.

    def roc(params):
        return f"{int(params['date'][:4]) - 1911}/{params['date'][4:6]}/02"

    def garbled(url, params):
        return {'fields': ['日期', '最高價', '最低價'], 'data': [[roc(params), 'x', '9']]}
    with pytest.raises(trade.OfficialUnavailable):
        OFFICIAL_ROWS('1102', 'TW', start, until, request=garbled)

    def blank(url, params):
        return {'fields': ['日期', '最高價', '最低價'], 'data': [[roc(params), '', '']]}
    with pytest.raises(trade.OfficialUnavailable):
        OFFICIAL_ROWS('1103', 'TW', start, until, request=blank)

    def empty(url, params):
        return {'fields': ['日期', '最高價', '最低價'], 'data': []}
    with pytest.raises(trade.OfficialUnavailable):
        OFFICIAL_ROWS('1101', 'TW', start, until, request=empty)
    assert get('trade:month-hl:TW:1101:202512') is None  # A bad month is never cached.

    def broken(url, params):
        return {'stat': 'error'}
    with pytest.raises(trade.OfficialUnavailable):
        OFFICIAL_ROWS('2317', 'TW', start, until, request=broken)


def test_lapsed_worker_does_not_write(client, monkeypatch):
    monkeypatch.setattr(trade, 'official_range_rows', lambda *a, **k: [])
    trade._official_worker('2330', 'TW', date(2026, 12, 14), 'trade:range:2330:2026-12-14', 'not-the-owner')
    assert get('trade:range:2330:2026-12-14') is None


def test_backoff_after_exchange_refusal(client, monkeypatch):
    class Resp:
        status_code = 403

    def refuse(*a, **k):
        err = RuntimeError('waf')
        err.response = Resp()
        raise err
    monkeypatch.setattr(trade, 'official_range_rows', refuse)
    until = date(2026, 12, 14)
    assert trade.start_official_range('2330', until, 'trade:range:2330:2026-12-14', 'TW')['reason'] == 'official_pending'
    assert get('trade:range:2330:2026-12-14')['reason'] == 'official_failed'
    assert trade.start_official_range('2317', until, 'trade:range:2317:2026-12-14', 'TW')['reason'] == 'official_failed'


def test_worker_busy_is_not_reported_as_pending(client):
    from app.db import acquire_lease
    assert acquire_lease(trade.WORKER_KEY, 60)
    span = trade.start_official_range('2330', date(2026, 12, 14), 'trade:range:2330:2026-12-14', 'TW')
    assert span['reason'] == 'official_busy'


def test_same_symbol_running_reports_pending(client, monkeypatch):
    monkeypatch.setattr(trade, '_spawn', lambda target, *args: None)  # Leave the worker "running".
    key = 'trade:range:2330:2026-12-14'
    assert trade.start_official_range('2330', date(2026, 12, 14), key, 'TW')['reason'] == 'official_pending'
    assert trade.start_official_range('2330', date(2026, 12, 14), key, 'TW')['reason'] == 'official_pending'
    assert trade.start_official_range('2317', date(2026, 12, 14), 'trade:range:2317:2026-12-14', 'TW')['reason'] == 'official_busy'


def test_official_request_retries_once_on_timeout(monkeypatch):
    import requests
    import app.providers.taiwan_official as official
    calls = []

    def flaky(url, params=None, **kw):
        calls.append(kw)
        if len(calls) == 1:
            raise requests.ConnectTimeout('slow')
        return {'ok': True}
    monkeypatch.setattr(official, '_request', flaky)
    assert trade._official_request('https://www.tpex.org.tw/x', {}) == {'ok': True}
    assert len(calls) == 2 and calls[0]['socket_timeout'] == (5, 20)
    calls.clear()
    monkeypatch.setattr(official, '_request', lambda *a, **k: (_ for _ in ()).throw(requests.ConnectTimeout('slow')))
    with pytest.raises(requests.ConnectTimeout):
        trade._official_request('https://www.tpex.org.tw/x', {})


def test_official_request_retries_time_budget_not_size(monkeypatch):
    import app.providers.taiwan_official as official
    from app.providers.bounded_http import ResourceLimitError
    calls = []

    def slow(url, params=None, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise ResourceLimitError('回應超過時間預算，停止下載')
        return {'ok': True}
    monkeypatch.setattr(official, '_request', slow)
    assert trade._official_request('https://www.tpex.org.tw/x', {}) == {'ok': True} and len(calls) == 2
    calls.clear()

    def big(url, params=None, **kw):
        calls.append(1)
        raise ResourceLimitError('回應超過大小預算，停止下載')
    monkeypatch.setattr(official, '_request', big)
    with pytest.raises(ResourceLimitError):
        trade._official_request('https://www.tpex.org.tw/x', {})
    assert len(calls) == 1


def test_cached_months_answer_immediately(client, monkeypatch):
    until = date(2026, 12, 14)
    for first in trade._months(until - timedelta(days=364), until)[:-1]:
        put(f'trade:month-hl:TW:2330:{first:%Y%m}', [[first.replace(day=2).isoformat(), '10', '9']] * 1)
    rows = [(f'2026-{m:02d}-{d:02d}', Decimal('10'), Decimal('9')) for m in range(1, 13) for d in range(1, 12)
            if date(2026, m, d) <= until] + [('2026-12-14', Decimal('11'), Decimal('9'))]
    monkeypatch.setattr(trade, 'official_range_rows', lambda *a, **k: rows)
    span = trade.start_official_range('2330', until, 'trade:range:2330:2026-12-14', 'TW')
    assert span['state'] == 'ok' and span['to'] == '2026-12-14'
    assert trade.acquire_lease(trade.WORKER_KEY, 5)  # Lease released after the inline answer.


def test_uncached_months_stay_pending(client, monkeypatch):
    monkeypatch.setattr(trade, 'INLINE_WAIT', 0.01)
    monkeypatch.setattr(trade, '_spawn', lambda *a: None)  # Worker still running in the background.
    span = trade.start_official_range('2330', date(2026, 12, 14), 'trade:range:2330:2026-12-14', 'TW')
    assert span == {'state': 'unavailable', 'reason': 'official_pending'}


def test_card_polls_while_pending(client, monkeypatch):
    monkeypatch.delenv('FINMIND_TOKEN', raising=False)
    monkeypatch.setattr(trade, '_spawn', lambda *a: None)
    headers = login(client, monkeypatch)
    q = client.get('/trade/quote/2330', headers=headers).json()
    assert q['year_range_pending'] is True
    form = client.get('/trade/form').text
    assert 'loadQuote(true)' in form and 'MAX_POLLS=56' in form


def test_worker_releases_lease_when_store_fails(client, monkeypatch):
    owner = trade.acquire_lease(trade.WORKER_KEY, 60)

    def broken(*a, **k):
        raise RuntimeError('store down')
    monkeypatch.setattr(trade, 'put', broken)
    with pytest.raises(RuntimeError):
        trade._official_worker('2330', 'TW', date(2026, 12, 14), 'trade:range:2330:2026-12-14', owner)
    assert trade.acquire_lease(trade.WORKER_KEY, 5)


def test_light_live_endpoint(client, monkeypatch):
    headers = login(client, monkeypatch)
    seen = []
    monkeypatch.setattr(trade, 'live_quote', lambda code, market: seen.append((code, market)) or None)
    r = client.get('/trade/live/2330?market=TWO', headers=headers)
    assert r.status_code == 200 and r.json()['live_state'] == 'off' and seen == [('2330', 'TWO')]
    assert client.get('/trade/live/2330?market=US', headers=headers).status_code == 400
    assert client.get('/trade/live/23%2030', headers=headers).status_code == 400
    assert client.get('/trade/live/2330').status_code == 401
    assert client.get('/trade/quote/2330', headers=headers).json()['market'] == 'TW'


def test_live_mode_arms_a_signed_order_and_wakes_the_executor(client, monkeypatch):
    from app.services import spark_live
    from app.trading import live_ledger
    monkeypatch.setenv('TRADE_LIVE_ORDERS', 'true')
    monkeypatch.setenv('TRADE_SIGNING_KEY', 's' * 40)
    monkeypatch.setenv('SPARK_MAX_SHARES_PER_ORDER', '2000')
    monkeypatch.setenv('GITHUB_DISPATCH_TOKEN', 'token')
    spawned = []
    monkeypatch.setattr(spark_live, '_spawn', lambda target, *args: spawned.append(args))
    headers = login(client, monkeypatch)
    page = client.get('/trade/form').text
    assert 'const LIVE=true' in page and '確認下單' in page and '正式下單' in page
    # A page still showing the save-only mode cannot preview a live order.
    stale = client.post('/trade/preview', headers=headers, json=FORM)
    assert stale.status_code == 409 and '重新開啟' in stale.json()['detail']
    # A page loaded before the buy rule was named (or naming another rule) must be reopened.
    from app.trading import order_intents as oi
    assert f'const BUY_RULE="{oi.DEFAULT_BUY_RULE}"' in page
    for rule in (None, 'session_day', 'until_filled_v2'):
        old = {k: v for k, v in LIVE_FORM.items() if k != 'buy_rule'}
        if rule:
            old['buy_rule'] = rule
        r = client.post('/trade/preview', headers=headers, json=old)
        assert r.status_code == 409 and '買進規則已更新' in r.json()['detail']
    body = client.post('/trade/preview', headers=headers, json=LIVE_FORM).json()
    assert body['intent']['market'] == 'TW' and body['intent']['buy_rule'] == 'until_filled'
    r = client.post('/trade/intents', headers=headers, json={'confirm': body['confirm'], 'pin': PIN})
    assert r.status_code == 200 and r.json()['execution_status'] == 'scheduled' and r.json()['sent_to_broker'] is False
    row = live_ledger.get_intent(r.json()['id'])
    assert row.state == 'armed' and live_ledger.verify('s' * 40, row) and row.owner == OWNER
    import json as _json
    assert _json.loads(row.payload)['buy_rule'] == 'until_filled'  # The confirmed rule is signed with the order.
    assert spawned == [('token', 'lungDa/Stock-research-robot', 'trade-wake.yml')]
    again = client.post('/trade/intents', headers=headers, json={'confirm': body['confirm'], 'pin': PIN})
    assert again.json()['execution_status'] == 'scheduled' and len(spawned) == 1  # No second order, no second wake.
    assert again.json()['id'] == r.json()['id']
    # A retry after the confirmation expired still answers from the ledger (and sends nothing new).
    from app.api import trade as trade_api
    from app.db import get, put
    key = 'trade:confirm:' + trade_api.digest(body['confirm'])
    put(key, {**get(key), 'expires': 0})
    late = client.post('/trade/intents', headers=headers, json={'confirm': body['confirm'], 'pin': PIN})
    assert late.status_code == 200 and late.json()['execution_status'] == 'scheduled' and len(spawned) == 1
    assert live_ledger.request_cancel(r.json()['id'], OWNER) == 'cancelled'
    ended = client.post('/trade/intents', headers=headers, json={'confirm': body['confirm'], 'pin': PIN}).json()
    assert ended['status'] == 'cancelled' and ended['execution_status'] == 'ended'
    # A leg above the per-order share cap is refused at preview, before any confirmation.
    monkeypatch.setenv('SPARK_MAX_SHARES_PER_ORDER', '1000')
    r = client.post('/trade/preview', headers=headers, json=LIVE_FORM)
    assert r.status_code == 422 and r.json()['detail'] == 'over_shares_per_order'


def test_live_mode_needs_a_signing_key_and_wake_token(client, monkeypatch):
    monkeypatch.setenv('TRADE_LIVE_ORDERS', 'true')
    monkeypatch.delenv('TRADE_SIGNING_KEY', raising=False)
    monkeypatch.setenv('GITHUB_DISPATCH_TOKEN', 'token')
    assert 'const LIVE=false' in client.get('/trade/form').text
    monkeypatch.setenv('TRADE_SIGNING_KEY', 's' * 40)
    monkeypatch.delenv('GITHUB_DISPATCH_TOKEN')
    assert 'const LIVE=false' in client.get('/trade/form').text


def test_save_only_preview_cannot_be_confirmed_as_a_live_order(client, monkeypatch):
    from app.services import spark_live
    from app.trading import live_ledger
    monkeypatch.setattr(spark_live, '_spawn', lambda *a: None)
    headers = login(client, monkeypatch)
    body = client.post('/trade/preview', headers=headers, json=FORM).json()
    assert body['intent']['execution'] == 'save_only' and 'buy_rule' not in body['intent']
    monkeypatch.setenv('TRADE_LIVE_ORDERS', 'true')  # Switched on while the card is open.
    monkeypatch.setenv('TRADE_SIGNING_KEY', 's' * 40)
    monkeypatch.setenv('GITHUB_DISPATCH_TOKEN', 'token')
    monkeypatch.setenv('SPARK_MAX_SHARES_PER_ORDER', '2000')
    r = client.post('/trade/intents', headers=headers, json={'confirm': body['confirm'], 'pin': PIN})
    assert r.status_code == 410 and live_ledger.live_intents() == []


def test_line_order_list_and_cancel(client, monkeypatch):
    from app.channels.commands import handle
    from app.trading import live_ledger
    monkeypatch.setenv('TRADE_SIGNING_KEY', 's' * 40)
    intent = {'symbol': '2330', 'buy_price': '940.00', 'sell_price': '990.00', 'shares': 10, 'session': '2026-12-16'}
    live_ledger.create_intent('s' * 40, 'abcdef0123456789abcd', OWNER, intent)
    assert handle(OTHER, '查單') == '目前沒有開放下單。'
    assert 'abcdef01 2330' in handle(OWNER, '查單') and '待買進' in handle(OWNER, '查單')
    assert handle(OWNER, '取消 99999999').startswith('找不到')
    assert handle(OTHER, '取消 abcdef01') == '目前沒有開放下單。'
    assert handle(OWNER, '取消 abcdef01') == '已取消，不會再送單。'
    assert live_ledger.get_intent('abcdef0123456789abcd').state == 'cancelled'
    assert handle(OWNER, '取消追蹤2330') != '已取消，不會再送單。'


def test_swapped_live_confirmation_record_is_refused(client, monkeypatch):
    from app.api import trade as trade_api
    from app.db import get, put
    from app.services import spark_live
    from app.trading import live_ledger, order_intents as oi
    monkeypatch.setenv('TRADE_LIVE_ORDERS', 'true')
    monkeypatch.setenv('TRADE_SIGNING_KEY', 's' * 40)
    monkeypatch.setenv('SPARK_MAX_SHARES_PER_ORDER', '2000')
    monkeypatch.setenv('GITHUB_DISPATCH_TOKEN', 'token')
    monkeypatch.setattr(spark_live, '_spawn', lambda *a: None)
    headers = login(client, monkeypatch)
    shown = client.post('/trade/preview', headers=headers, json=LIVE_FORM).json()
    other = client.post('/trade/preview', headers=headers, json={**LIVE_FORM, 'quantity': '10'}).json()
    # A database writer copies another internally consistent order into the shown confirmation.
    key = 'trade:confirm:' + trade_api.digest(shown['confirm'])
    swapped = get('trade:confirm:' + trade_api.digest(other['confirm']))
    assert swapped['fingerprint'] == oi.fingerprint(swapped['intent'])
    put(key, swapped)
    r = client.post('/trade/intents', headers=headers, json={'confirm': shown['confirm'], 'pin': PIN})
    assert r.status_code == 410 and live_ledger.live_intents() == []


def test_card_order_end_to_end_keeps_buying_under_the_confirmed_rule(client, monkeypatch):
    """LINE card -> signed ledger row -> executor with a fake broker, over three sessions. Nothing real is sent."""
    from app.services import spark_live
    from app.trading import live_executor as lx
    from app.trading import live_ledger
    from tests.test_live_executor import Broker, at, close, new_day, run
    monkeypatch.setenv('TRADE_LIVE_ORDERS', 'true')
    monkeypatch.setenv('TRADE_SIGNING_KEY', 's' * 40)
    monkeypatch.setenv('SPARK_MAX_SHARES_PER_ORDER', '2000')
    monkeypatch.setenv('GITHUB_DISPATCH_TOKEN', 'token')
    monkeypatch.setattr(spark_live, '_spawn', lambda *a: None)
    headers = login(client, monkeypatch)
    form = {**LIVE_FORM, 'quantity': '10'}
    body = client.post('/trade/preview', headers=headers, json=form).json()
    r = client.post('/trade/intents', headers=headers, json={'confirm': body['confirm'], 'pin': PIN})
    assert r.status_code == 200, r.text
    session = date.fromisoformat(r.json()['session'])
    env = {'TRADE_SIGNING_KEY': 's' * 40, 'TRADE_OWNER_LINE_ID': OWNER, 'SPARK_MAX_SHARES_PER_ORDER': '2000',
           'SPARK_MAX_NOTIONAL_PER_ORDER': '3000000', 'SPARK_MAX_ORDERS_PER_DAY': '5',
           'SPARK_MAX_NOTIONAL_PER_DAY': '5000000'}
    broker, notices = Broker(), []
    broker.today = session

    def executor():
        return lx.Executor(broker, env=env, is_session=lambda day: day.weekday() < 5,
                           notify_send=lambda owner, text, key: notices.append(text))
    try:
        ex = executor()
        run(ex, at(session, 9, 0, 5))
        assert [(o.side, o.board, o.shares, o.price) for o in broker.sent] == [('buy', 'odd', 10, Decimal('940.00'))]
        broker.fill(broker.sent[0], 3, 939.0)
        close(ex, session)
        row = live_ledger.get_intent(r.json()['id'])
        assert (row.state, row.bought) == ('holding', 3)
        nxt = session + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        new_day(broker, nxt)
        broker.store['StkStoreList'][0].update(TradingQty=3, OddTradingQty=3)
        ex = executor()
        run(ex, at(nxt, 9, 0, 5))
        assert [(o.side, o.shares) for o in broker.sent[1:]] == [('sell', 3), ('buy', 7)]
        broker.fill(broker.sent[1], 1, 990.0)
        broker.fill(broker.sent[2], 2, 940.0)
        close(ex, nxt)
        row = live_ledger.get_intent(r.json()['id'])
        assert (row.state, row.bought, row.sold) == ('holding', 5, 1)
        third = nxt + timedelta(days=1)
        while third.weekday() >= 5:
            third += timedelta(days=1)
        new_day(broker, third)
        broker.store['StkStoreList'][0].update(TradingQty=4, OddTradingQty=4)
        ex = executor()
        run(ex, at(third, 9, 0, 5))
        assert [(o.side, o.shares) for o in broker.sent[3:]] == [('sell', 4), ('buy', 5)]
        broker.fill(broker.sent[4], 5, 940.0)
        close(ex, third)
        row = live_ledger.get_intent(r.json()['id'])
        assert (row.state, row.bought, row.sold) == ('holding', 10, 1)
        assert not any('沒買到的' in t for t in notices[-2:])  # Bought in full: no more buying.
    finally:
        live_ledger.use_key(None)
        from app.db import Lease, Session
        with Session.begin() as s:
            s.query(Lease).delete()


def test_live_card_needs_its_limits_set_at_preview_and_confirm(client, monkeypatch):
    from app.services import spark_live
    from app.trading import live_ledger
    monkeypatch.setattr(spark_live, '_spawn', lambda *a: None)
    headers = login(client, monkeypatch)
    monkeypatch.delenv('SPARK_MAX_NOTIONAL_PER_ORDER')
    assert client.post('/trade/preview', headers=headers, json={**FORM, 'quantity': '10'}).status_code == 200  # Test cards send nothing.
    monkeypatch.setenv('TRADE_LIVE_ORDERS', 'true')
    monkeypatch.setenv('TRADE_SIGNING_KEY', 's' * 40)
    monkeypatch.setenv('GITHUB_DISPATCH_TOKEN', 'token')
    monkeypatch.setenv('SPARK_MAX_SHARES_PER_ORDER', '2000')
    r = client.post('/trade/preview', headers=headers, json=LIVE_FORM)
    assert r.status_code == 503 and '額度未設定' in r.json()['detail']
    monkeypatch.setenv('SPARK_MAX_NOTIONAL_PER_ORDER', '3000000')
    monkeypatch.delenv('SPARK_MAX_SHARES_PER_ORDER')
    r = client.post('/trade/preview', headers=headers, json=LIVE_FORM)
    assert r.status_code == 503 and '額度未設定' in r.json()['detail']
    monkeypatch.setenv('SPARK_MAX_SHARES_PER_ORDER', '2000')
    body = client.post('/trade/preview', headers=headers, json=LIVE_FORM).json()
    monkeypatch.delenv('SPARK_MAX_SHARES_PER_ORDER')  # Removed while the card is open.
    r = client.post('/trade/intents', headers=headers, json={'confirm': body['confirm'], 'pin': PIN})
    assert r.status_code == 503 and '額度未設定' in r.json()['detail'] and live_ledger.live_intents() == []


def test_line_kill_switch_owner_only(client, monkeypatch):
    from app.channels.commands import handle
    from app.db import get, put
    assert handle(OTHER, '停止下單') == '目前沒有開放下單。' and get('trade:kill', None) is None
    assert handle(OTHER, '恢復下單') == '目前沒有開放下單。'
    assert handle(OTHER, '交易狀態') == '目前沒有開放下單。'
    assert handle(OWNER, '交易狀態').startswith('下單開關：運作中')
    assert handle(OWNER, '緊急停止').startswith('已停止下單')
    assert get('trade:kill') is True and get('trade:kill:event')['action'] == 'stop'
    assert handle(OWNER, '交易狀態').startswith('下單開關：已停止')
    assert handle(OWNER, '恢復下單').startswith('已恢復下單')
    assert get('trade:kill') is False and get('trade:kill:event')['action'] == 'resume'
    # Stopping needs only the owner id: it works even when the order card is not configured.
    monkeypatch.setenv('LIFF_ID', '')
    put('trade:kill', False)
    assert handle(OWNER, '停止下單').startswith('已停止下單') and get('trade:kill') is True


def test_line_kill_switch_reports_failed_write(client, monkeypatch):
    from app.channels import commands
    from app.db import get
    import app.db as db
    def broken(lock_key, decide, timeout_seconds=None):
        raise RuntimeError('db down')
    monkeypatch.setattr(db, 'update_locked', broken)
    assert commands.handle(OWNER, '停止下單').startswith('無法確認是否已停止')
    assert '可能已恢復下單' in commands.handle(OWNER, '恢復下單')
    assert get('trade:kill', None) is None


def test_line_kill_switch_unconfirmed_resume_never_claims_stopped(client, monkeypatch):
    """Written but not read back: the reply must not say trading is still stopped."""
    from app.channels import commands
    import app.db as db
    real_get = db.get
    commands.handle(OWNER, '停止下單')
    def flaky(key, default=None):
        if key == 'trade:kill':
            raise RuntimeError('read failed')
        return real_get(key, default)
    monkeypatch.setattr(db, 'get', flaky)
    reply = commands.handle(OWNER, '恢復下單')
    assert '可能已恢復下單' in reply and '維持停止' not in reply


def test_line_kill_switch_older_event_never_overrides_newer(client):
    from app.channels import commands
    from app.db import get
    assert commands.respond(OWNER, '停止下單', sent_at=2000)['text'].startswith('已停止下單')
    late_resume = commands.respond(OWNER, '恢復下單', sent_at=1000)['text']  # Sent earlier, processed later.
    assert late_resume.startswith('這個指令比目前的開關設定還早') and get('trade:kill') is True
    assert commands.respond(OWNER, '恢復下單', sent_at=2000)['text'].startswith('這個指令')  # Same time: stop wins.
    assert commands.respond(OWNER, '恢復下單', sent_at=3000)['text'].startswith('已恢復下單（')
    assert get('trade:kill') is False
    assert commands.respond(OWNER, '停止下單', sent_at=2500)['text'].startswith('這個指令')
    assert commands.respond('U' + 'c' * 32, '停止下單', sent_at=9000)['text'] == '目前沒有開放下單。'


def test_line_kill_status_reads_like_the_executor(client):
    from app.channels.commands import handle
    from app.db import put
    for value in (1, 'false', {'on': False}):  # The executor treats any truthy value as stopped.
        put('trade:kill', value)
        assert handle(OWNER, '交易狀態').startswith('下單開關：已停止')


def test_line_kill_switch_concurrent_commands_end_on_the_newest(client, monkeypatch):
    """Many stop/resume commands at once, in any order: the newest event decides."""
    import random
    import threading
    from app.channels import commands
    from app.db import get
    events = [(1000 + i, '停止下單' if i % 2 else '恢復下單') for i in range(20)]
    random.Random(7).shuffle(events)
    results = []
    def run(text, ts):
        results.append(commands.respond(OWNER, text, sent_at=ts)['text'])
    threads = [threading.Thread(target=run, args=(text, ts)) for ts, text in events]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    newest = max(events)
    assert get('trade:kill') is (newest[1] == '停止下單')
    assert get('trade:kill:event')['line_ts'] == newest[0]
    # Every command got a definite answer: applied, or ignored as older. None timed out.
    assert len(results) == 20 and all(r.startswith(('已停止下單（', '已恢復下單（', '這個指令比目前')) for r in results)


def test_locked_update_serialises_read_and_write(client):
    from app.db import get, update_locked
    assert update_locked('lock:test', lambda cur: ({'lock:test': {'n': 1}}, cur)) is None
    assert update_locked('lock:test', lambda cur: ({'lock:test': {'n': cur['n'] + 1}}, cur['n'])) == 1
    assert update_locked('lock:test', lambda cur: (None, 'kept')) == 'kept' and get('lock:test') == {'n': 2}


@pytest.mark.parametrize('stamp', [None, '1000', True, -5, 1.5])
def test_line_resume_needs_a_valid_event_time(client, stamp):
    from app.channels import commands
    from app.db import get
    assert commands.respond(OWNER, '停止下單', sent_at=stamp)['text'].startswith('已停止下單')  # Stop still applies.
    assert commands.respond(OWNER, '恢復下單', sent_at=stamp)['text'].startswith('無法確認這個指令的送出時間')
    assert get('trade:kill') is True


def test_line_kill_replayed_success_is_rechecked(client):
    """A stored 「已停止下單」 sent again after a newer resume must not claim the switch is on."""
    from app.channels import commands
    stop = commands.respond(OWNER, '停止下單', sent_at=1_700_000_000_000)
    assert stop['text'].startswith('已停止下單（') and '送出途中的委託仍可能送出' in stop['text']
    assert commands.kill_replay(OWNER, '停止下單', 1_700_000_000_000, stop) == stop  # Still current.
    commands.respond(OWNER, '恢復下單', sent_at=1_700_000_100_000)
    stale = commands.kill_replay(OWNER, '停止下單', 1_700_000_000_000, stop)['text']
    assert '之後開關設定又變更了' in stale and '目前下單開關：運作中' in stale
    other = {'type': 'text', 'text': '無法確認是否已停止。'}
    assert commands.kill_replay(OWNER, '停止下單', 1, other) is other  # Failures stay as they were.
    assert commands.kill_replay(OWNER, '查 2330', 1, stop) is stop


def test_line_kill_replay_rereads_status_and_never_keeps_a_stale_claim(client, monkeypatch):
    from app.channels import commands
    commands.respond(OWNER, '停止下單', sent_at=1_700_000_000_000)
    status = commands.respond(OWNER, '交易狀態')
    assert status['text'].startswith('下單開關：已停止')
    commands.respond(OWNER, '恢復下單', sent_at=1_700_000_100_000)
    assert commands.kill_replay(OWNER, '交易狀態', None, status)['text'].startswith('下單開關：運作中')
    stop = {'type': 'text', 'text': '已停止下單（舊）'}
    import app.db as db
    monkeypatch.setattr(db, 'get_many', lambda keys: (_ for _ in ()).throw(RuntimeError('db down')))
    unsure = commands.kill_replay(OWNER, '停止下單', 1_700_000_000_000, stop)['text']
    assert unsure.startswith('這是先前「停止下單」指令的回覆') and '已停止下單' not in unsure


def test_line_performance_command_owner_only(client, monkeypatch):
    from app.channels.commands import handle
    assert handle(OTHER, '績效') == '目前沒有開放下單。'
    text = handle(OWNER, '持倉')
    assert text.startswith('系統下單績效') and '目前沒有持倉' in text
    # The enforced gate's verdict, not the old shadow wording.
    assert text.endswith('進場風控：正常') and '只記錄不擋單' not in text


def test_line_kill_reply_when_a_newer_command_lands_before_the_confirm_read(client, monkeypatch):
    """Root cause of the 2026-12-22 CI failure: the confirm read ran outside the lock, so a newer
    command landing in between turned a correctly applied (then superseded) command's reply into
    「無法確認」. The switch itself always ended on the newest event."""
    from app import db
    from app.channels import commands
    real_get = db.get
    fired = []

    def racing_get(key, default=None):
        if key == 'trade:kill' and not fired:
            fired.append(1)
            assert commands.respond(OWNER, '恢復下單', sent_at=2000)['text'].startswith('已恢復下單（')
        return real_get(key, default)
    monkeypatch.setattr(db, 'get', racing_get)
    text = commands.respond(OWNER, '停止下單', sent_at=1000)['text']
    assert fired and db.get('trade:kill') is False and db.get('trade:kill:event')['line_ts'] == 2000
    assert text.startswith('已停止下單（') and '之後又有更新的指令' in text


def test_line_resume_superseded_by_a_newer_stop_says_stopped(client, monkeypatch):
    from app import db
    from app.channels import commands
    real_get = db.get
    fired = []

    def racing_get(key, default=None):
        if key == 'trade:kill' and not fired:
            fired.append(1)
            commands.respond(OWNER, '停止下單', sent_at=3000)
        return real_get(key, default)
    monkeypatch.setattr(db, 'get', racing_get)
    text = commands.respond(OWNER, '恢復下單', sent_at=2500)['text']
    assert db.get('trade:kill') is True
    assert text.startswith('已恢復下單（') and '目前開關以那一筆為準：已停止' in text
