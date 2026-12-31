"""Items 23-28: failure situations that had no protection before 2026-12-31 (fake broker, test ledger)."""
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from app.channels import commands
from app.providers import yuanta_spark as ys
from app.providers import yuanta_spark_orders as so
from app.trading import live_ledger as ledger
from jobs import ledger_check as lc
from tests import test_live_executor as base
from tests.test_live_executor import DAY1, KEY, OWNER, Broker, arm, at, make, run
from tests.test_live_executor_scenarios import Crash, drop_lease

release_leases = base.release_leases
signing_key = base.signing_key
ODD = dict(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
ID = 'i' * 20


def started(notices=None):
    arm(**ODD)
    broker = Broker()
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    assert len(broker.sent) == 1
    return broker, ex


def cancels(broker):
    return [r for r in broker.sent if r.action == 'cancel']


# -- 25: a cancel is not lost ------------------------------------------------
def test_cancel_that_never_went_out_is_sent_again():
    broker, ex = started()
    real, failed = broker.place_stock_order, []

    def flaky(request, **kw):
        if not failed:
            failed.append(1)
            raise so.OrderNotSent('session_lost')
        return real(request, **kw)
    broker.place_stock_order = flaky
    ledger.request_cancel(ID, OWNER)
    run(ex, at(DAY1, 9, 1))
    assert not cancels(broker) and ledger.orders_for(ID)[0].cancel_state == 'not_sent'
    run(ex, at(DAY1, 9, 1, 3))          # Same report as before the try: wait for a newer one.
    assert not cancels(broker)
    for minute in (2, 3, 4):
        run(ex, at(DAY1, 9, minute))
    assert len(cancels(broker)) == 1 and ledger.orders_for(ID)[0].cancel_state == 'sent'


def test_cancel_cut_off_by_a_crash_is_sent_by_the_next_run():
    broker, ex = started()
    real = broker.place_stock_order

    def die(request, **kw):
        raise Crash()
    broker.place_stock_order = die
    ledger.request_cancel(ID, OWNER)
    with pytest.raises(Crash):
        run(ex, at(DAY1, 9, 1))
    assert ledger.orders_for(ID)[0].cancel_state == 'requested'
    broker.place_stock_order = real
    drop_lease()
    ex = make(broker)
    for minute in (2, 3):
        run(ex, at(DAY1, 9, minute))
    assert len(cancels(broker)) == 1


def test_unclear_cancel_stops_after_three_tries_and_tells_the_owner():
    notices = []
    broker, ex = started(notices)
    broker.outcome = lambda request: ys.OrderOutcome('unknown', 'reply_failed')
    ledger.request_cancel(ID, OWNER)
    for minute in range(1, 9):
        run(ex, at(DAY1, 9, minute))
    assert len(cancels(broker)) == 3 and ledger.orders_for(ID)[0].cancel_state == 'gave_up'
    assert [key.rsplit(':', 1)[1] for _, _, key in notices if 'cancel_' in key] == ['cancel_retry', 'cancel_unknown']


def test_unclear_cancel_is_not_repeated_once_the_report_shows_it_gone():
    broker, ex = started()
    broker.outcome = lambda request: ys.OrderOutcome('unknown', 'reply_failed')
    ledger.request_cancel(ID, OWNER)
    run(ex, at(DAY1, 9, 1))
    broker.orders[0]['OrderStatus'] = 30
    for minute in (2, 3):
        run(ex, at(DAY1, 9, minute))
    assert len(cancels(broker)) == 1


def test_refused_cancel_is_not_repeated():
    broker, ex = started()
    broker.outcome = lambda request: ys.OrderOutcome('rejected', 'err_1')
    ledger.request_cancel(ID, OWNER)
    for minute in (1, 2, 3):
        run(ex, at(DAY1, 9, minute))
    assert len(cancels(broker)) == 1


# -- 24: the owner hears about it ---------------------------------------------
def test_notice_survives_a_line_outage_and_is_sent_once():
    arm(**ODD)
    broker, got, tries, down = Broker(), [], [], [True]
    ex = make(broker)

    def send(owner, text, key):
        tries.append(key)
        if down[0]:
            raise ConnectionError()
        got.append(key)
    ex.notify_send = send
    for second in range(5, 60, 3):
        run(ex, at(DAY1, 9, 0, second))
    assert 0 < len(tries) <= 5          # Not one try every pass.
    down[0] = False
    for minute in range(1, 20):
        run(ex, at(DAY1, 9, minute))
    assert len(got) == 1


def test_undelivered_notices_are_counted_for_the_order_list():
    ledger.notify('old', OWNER, 'x')
    ledger.notify('sent', OWNER, 'x')
    ledger.mark_notice('sent', True)
    now = ledger.pending_notices()[0].created_at
    assert ledger.undelivered_notices(OWNER, now=now + 10) == 0      # Just queued: normal.
    assert ledger.undelivered_notices(OWNER, now=now + 600) == 1
    assert ledger.undelivered_notices('U' + 'b' * 32, now=now + 600) == 0


# -- 25: stop new orders / cancel / existing orders are told apart ---------------
@pytest.fixture
def line(monkeypatch):
    from app.api import trade
    from app.services import freshness, spark_live
    state = {'now': at(DAY1, 10, 0), 'alive': True, 'woken': 0, 'heartbeat': {'orders': True}}
    monkeypatch.setenv('TRADE_OWNER_LINE_ID', OWNER)
    monkeypatch.setenv('TRADE_SIGNING_KEY', KEY)
    monkeypatch.setattr(trade, 'ready', lambda cfg=None: True)
    monkeypatch.setattr(freshness, 'local_now', lambda: state['now'])
    monkeypatch.setattr(spark_live, 'watcher_alive', lambda *a: state['alive'])
    monkeypatch.setattr('app.db.get', lambda key, default=None, _real=__import__('app.db', fromlist=['get']).get: (
        state['heartbeat'] if key == spark_live.HEARTBEAT_KEY else _real(key, default)))
    monkeypatch.setattr(trade, 'wake_executor', lambda: state.__setitem__('woken', state['woken'] + 1))
    return state


def test_cancel_reply_while_the_program_runs(line):
    started()
    text = commands.cancel_reply(OWNER, ID)
    assert '撤掉今天還沒成交的 1 筆' in text and '不等於已撤單' in text and line['woken'] == 0


def test_cancel_reply_says_when_the_program_is_not_running_and_wakes_it(line):
    started()
    line['alive'] = False
    text = commands.cancel_reply(OWNER, ID)
    assert '沒有在執行' in text and '元大 App 刪單' in text and line['woken'] == 1


def test_cancel_reply_after_the_cancel_deadline(line):
    started()
    line['now'] = at(DAY1, 13, 25)
    assert '已過撤單截止時間 13:25' in commands.cancel_reply(OWNER, ID)


def test_cancel_reply_without_a_resting_order(line):
    broker, ex = started()
    broker.fill(broker.sent[0], 10, 940.0)
    run(ex, at(DAY1, 9, 5))
    assert '沒有還在元大等待成交' in commands.cancel_reply(OWNER, ID)


def test_stop_lists_the_existing_orders_it_does_not_touch(line):
    started()
    text = commands.kill_command(OWNER, '停止下單', sent_at=1000)
    assert text.startswith('已停止下單') and '今天還有 1 筆在元大' in text
    assert '2330 買 10 股 @ 940.00' in text and '停止下單不會撤掉' in text
    assert '今天還有 1 筆在元大' in commands.kill_command(OWNER, '交易狀態')
    row = ledger.get_intent(ID)
    assert ledger.move_intent(row, state='frozen', reason='test')
    assert '已暫停，請到元大 App 刪單' in commands.kill_command(OWNER, '交易狀態')


def test_stop_still_works_when_existing_orders_cannot_be_read(line, monkeypatch):
    from app.db import get
    monkeypatch.setattr(ledger, 'orders_on', lambda day: (_ for _ in ()).throw(RuntimeError()))
    text = commands.kill_command(OWNER, '停止下單', sent_at=1000)
    assert text.startswith('已停止下單') and '讀不到，請到元大 App 確認' in text and get('trade:kill') is True


# -- 23: the same card sent twice by mistake -------------------------------------
def test_card_shows_unfinished_orders_on_the_same_stock(monkeypatch):
    from app.api import trade
    arm(**ODD)
    mine = base.intent(**ODD)
    assert trade._same_symbol_open(OWNER, mine) == [
        {'id': 'iiiiiiii', 'buy_price': '940.00', 'shares': 10, 'bought': 0, 'sold': 0, 'same': True}]
    assert trade._same_symbol_open(OWNER, {**mine, 'buy_price': '939.00'})[0]['same'] is False
    assert trade._same_symbol_open(OWNER, {**mine, 'symbol': '2317'}) == []
    monkeypatch.setattr(ledger, 'owner_intents', lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    assert trade._same_symbol_open(OWNER, mine) is None


# -- 28: the certificate does not expire unnoticed ---------------------------------
def pfx(tmp_path, days):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'SECRET-NAME')])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - timedelta(days=400)).not_valid_after(now + timedelta(days=days))
            .sign(key, hashes.SHA256()))
    path = tmp_path / 'c.pfx'
    path.write_bytes(pkcs12.serialize_key_and_certificates(
        b'x', key, cert, None, serialization.BestAvailableEncryption(b'pw')))
    return str(path)


def test_certificate_day_is_stored_without_anything_else(tmp_path):
    path = pfx(tmp_path, 20)
    word, docs = ys.cert_expiry_docs(path, {'YUANTA_SPARK_PFX_PASSWORD': 'pw'})
    assert word == 'read' and list(docs) == [ys.CERT_KEY] and list(docs[ys.CERT_KEY]) == ['not_after']
    assert docs[ys.CERT_KEY]['not_after'] and 'SECRET' not in json.dumps(docs)
    assert ys.cert_expiry_docs('', {}) == ('no_certificate', {})


def test_certificate_reminders_once_per_step_then_daily_after_expiry():
    docs = {ys.CERT_KEY: {'not_after': '2027-03-31'}}
    sent = []

    def check(day, send=lambda *a: sent.append(a)):
        return lc.certificate(OWNER, send, day, read=lambda k, d=None: docs.get(k, d), write=docs.__setitem__)
    assert check(date(2027, 2, 1)) == 'ok' and not sent
    with pytest.raises(ConnectionError):
        check(date(2027, 3, 1), send=lambda *a: (_ for _ in ()).throw(ConnectionError()))
    assert check(date(2027, 3, 2)) == 'reminded' and len(sent) == 1   # The failed push was not counted.
    check(date(2027, 3, 3))
    assert len(sent) == 1
    check(date(2027, 3, 20))
    assert len(sent) == 2 and '剩 11 天' in sent[-1][1]
    check(date(2027, 4, 1))
    check(date(2027, 4, 2))
    assert len(sent) == 4 and '已在 2027-03-31 到期' in sent[-1][1]
    docs.clear()
    assert check(date(2027, 4, 3)) == 'unknown'


# -- Codex review round 1 (2026-12-31) ------------------------------------------------
def test_first_failed_cancel_warns_at_once_even_when_the_order_leaves_the_report():
    notices = []
    broker, ex = started(notices)
    broker.outcome = lambda request: ys.OrderOutcome('unknown', 'reply_failed')
    ledger.request_cancel(ID, OWNER)
    run(ex, at(DAY1, 9, 1))
    broker.orders = []                       # No report row from now on: no retry is possible.
    run(ex, at(DAY1, 9, 2))
    assert len(cancels(broker)) == 1 and any('現在仍可能成交' in text for _, text, _ in notices)


def test_slow_line_costs_one_try_per_pause_not_one_per_notice():
    broker, ex = started()
    tries = []

    def send(owner, text, key):
        tries.append(key)
        raise TimeoutError()
    ex.notify_send = send
    for n in range(5):
        ledger.notify(f'n{n}', OWNER, 'x')
    run(ex, at(DAY1, 9, 1))
    run(ex, at(DAY1, 9, 1, 3))
    assert len(tries) == 1
    run(ex, at(DAY1, 9, 1, 20))
    assert len(tries) == 2 and tries[0] != tries[1]   # The next notice, not the same one again.


@pytest.mark.parametrize('change, expected', [
    (lambda state, o: ledger.move_order(o, cancel_state='rejected'), '被元大拒絕'),
    (lambda state, o: ledger.move_order(o, cancel_state='gave_up'), '試了多次'),
    (lambda state, o: state.__setitem__('heartbeat', {'orders': False}), '沒有在執行')])
def test_cancel_reply_never_promises_what_cannot_happen(line, change, expected):
    started()
    change(line, ledger.orders_for(ID)[0])
    text = commands.cancel_reply(OWNER, ID)
    assert expected in text and 'App 刪單' in text


def test_frozen_order_still_resting_today_is_shown_on_the_card(monkeypatch):
    from app.api import trade
    started()
    assert ledger.move_intent(ledger.get_intent(ID), state='frozen', reason='test')
    monkeypatch.setattr(trade, 'local_now', lambda: at(DAY1, 11, 0))
    assert len(trade._same_symbol_open(OWNER, base.intent(**ODD))) == 1
    monkeypatch.setattr(trade, 'local_now', lambda: at(base.DAY2, 11, 0))
    assert trade._same_symbol_open(OWNER, base.intent(**ODD)) == []


def test_notice_left_after_the_last_run_goes_out_with_the_daily_check():
    ledger.notify('close', OWNER, '今日收盤：買進 10 股')
    sent = []
    assert lc.late_notices(lambda *a: (_ for _ in ()).throw(TimeoutError())) == 0
    assert lc.late_notices(lambda *a: sent.append(a)) == 1
    assert '延遲通知' in sent[0][1] and sent[0][2] == 'close'
    assert lc.late_notices(lambda *a: sent.append(a)) == 0


def test_unreadable_certificate_replaces_the_old_day_and_is_said_once(tmp_path):
    docs = {ys.CERT_KEY: {'not_after': '2030-01-01'}}
    word, new = ys.cert_expiry_docs(pfx(tmp_path, 20), {'YUANTA_SPARK_PFX_PASSWORD': 'bad'})
    docs.update(new)
    assert word == 'unreadable'
    sent = []
    for day in (1, 2):
        assert lc.certificate(OWNER, lambda *a: sent.append(a), date(2027, 1, day),
                              read=lambda k, d=None: docs.get(k, d), write=docs.__setitem__) == 'unreadable'
    assert len(sent) == 1


def test_second_card_previewed_before_the_first_was_confirmed_is_refused(monkeypatch):
    """Two cards opened side by side: both previews saw nothing, only one can be confirmed."""
    from fastapi.testclient import TestClient
    from app.api import trade
    from app.api.server import app
    monkeypatch.setenv('TRADE_SIGNING_KEY', KEY)
    monkeypatch.setattr(trade, 'owner_from', lambda authorization: OWNER)
    monkeypatch.setattr(trade, 'config', lambda: {'pin_hash': 'h'})
    monkeypatch.setattr(trade, 'pin_matches', lambda pin, stored: True)
    monkeypatch.setattr(trade, 'wake_executor', lambda: None)
    monkeypatch.setattr(trade, '_build', lambda data: {**base.intent(**ODD), 'execution': 'live_v1', 'buy_waits': False})
    body = {'execution': 'live_v1', 'buy_rule': 'until_filled', 'gain_only_text': True}
    with TestClient(app) as client:
        first, second = (client.post('/trade/preview', json=body).json() for _ in range(2))
        assert first['same_symbol_open'] == second['same_symbol_open'] == []

        def confirm(preview):
            return client.post('/trade/intents', json={'confirm': preview['confirm'], 'pin': '123456'})
        assert confirm(first).status_code == 200
        refused = confirm(second)
        assert refused.status_code == 409 and '重新預覽' in refused.json()['detail']
        assert confirm(first).status_code == 200                      # A retry of the same card still answers.
        assert len(ledger.owner_intents(OWNER)) == 1
        again = client.post('/trade/preview', json=body).json()       # Seen now: buying more on purpose works.
        assert len(again['same_symbol_open']) == 1 and confirm(again).status_code == 200
    assert len(ledger.owner_intents(OWNER)) == 2


def test_confirmation_is_refused_when_the_first_order_froze_with_an_order_at_the_broker():
    started()
    assert ledger.move_intent(ledger.get_intent(ID), state='frozen', reason='test')
    card = base.intent(**ODD)
    with pytest.raises(ledger.IntentsChanged):
        ledger.create_intent(KEY, 'n' * 20, OWNER, card, seen=set(), day=DAY1.isoformat())
    assert ledger.get_intent('n' * 20) is None
    assert ledger.create_intent(KEY, 'n' * 20, OWNER, card, seen={'iiiiiiii'}, day=DAY1.isoformat())
