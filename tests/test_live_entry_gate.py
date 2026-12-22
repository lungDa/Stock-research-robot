"""Enforced entry-risk gate: blocks new buys only, latches until 「恢復買進」, fails closed."""
from datetime import timedelta
from decimal import Decimal

import pytest

from app.trading import live_entry_gate as eg
from app.trading import live_ledger as ledger
from tests.test_live_executor import (DAY1, DAY2, DAY3, KEY, OWNER, Broker, at, close, intent, make,
                                      new_day, run)
from tests import test_live_executor  # noqa: F401  (its autouse fixtures: signing key, leases)

release_leases = test_live_executor.release_leases
signing_key = test_live_executor.signing_key
DAY4 = DAY3 + timedelta(days=1)


def real_now(monkeypatch):
    """Ledger rows carry wall-clock updated_at, so a resume is sent "now" in real time."""
    import time
    from datetime import datetime
    from app.services import freshness
    from app.services.freshness import TAIPEI
    monkeypatch.setattr(freshness, 'local_now', lambda: datetime.now(TAIPEI))
    monkeypatch.setenv('TRADE_OWNER_LINE_ID', OWNER)
    monkeypatch.setenv('TRADE_SIGNING_KEY', KEY)
    return int(time.time() * 1000)


def arm_as(intent_id, **kw):
    assert ledger.create_intent(KEY, intent_id, OWNER, intent(**kw), now=1_765_000_000)


def losing_round_trip(notices):
    """DAY1 buy 1000 @940, DAY2 sell @900: about 40,000 TWD realized loss on DAY2."""
    arm_as('a' * 20, sell_price='900.00', legs=[{'board': 'regular', 'shares': 1000}], shares=1000,
           notional='940000.00')
    broker = Broker()
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 1000, 940.0)
    close(ex, DAY1)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 1000
    ex = make(broker, notices=notices)
    run(ex, at(DAY2, 9, 0, 5))
    sell = [r for r in broker.sent if r.side == 'sell'][0]
    broker.fill(sell, 1000, 900.0)
    close(ex, DAY2)
    assert ledger.get_intent('a' * 20).state == 'done'
    return broker


def test_setting_defaults_to_enforced():
    assert eg.enforce_setting({}) == (True, True)
    assert eg.enforce_setting({'TRADE_ENTRY_RISK_ENFORCE': ''}) == (True, True)  # Unset Actions variable.
    assert eg.enforce_setting({'TRADE_ENTRY_RISK_ENFORCE': 'TRUE'}) == (True, True)
    assert eg.enforce_setting({'TRADE_ENTRY_RISK_ENFORCE': 'false'}) == (False, True)
    assert eg.enforce_setting({'TRADE_ENTRY_RISK_ENFORCE': 'off'}) == (True, False)  # Typo: still enforced.


def test_drawdown_blocks_new_buys_but_not_sells_and_holds_until_reset(monkeypatch):
    notices = []
    broker = losing_round_trip(notices)
    # DAY3: a new buy and an older holding that must still be sold.
    arm_as('b' * 20, session=DAY3.isoformat(), legs=[{'board': 'regular', 'shares': 1000}], shares=1000,
           notional='940000.00')
    new_day(broker, DAY3)
    ex = make(broker, notices=notices)
    run(ex, at(DAY3, 9, 0, 5))
    assert broker.sent[2:] == []
    assert ledger.get_intent('b' * 20).state == 'active'  # Same lifecycle as a used-up quota.
    assert ex.entry_risk['status'] == 'blocked' and 'drawdown' in ex.entry_risk['reasons']
    keys = [k for _, _, k in notices if k.startswith('entry_risk:')]
    run(ex, at(DAY3, 9, 1), mono=at(DAY3, 9, 1).timestamp() + 100)
    assert [k for _, _, k in notices if k.startswith('entry_risk:')] == keys and len(keys) == 1  # Once a day.
    assert '恢復買進' in [t for _, t, k in notices if k.startswith('entry_risk:')][0]

    # 「恢復買進」 from LINE: realized sessions up to DAY2 no longer count.
    from app.channels import commands
    from app.services import freshness
    stamp = real_now(monkeypatch)
    reply = commands.respond(OWNER, '恢復買進', sent_at=stamp)['text']
    assert reply.startswith('已恢復買進')
    again = commands.respond(OWNER, '恢復買進', sent_at=stamp - 1)['text']
    assert again.startswith('目前沒有被進場風控暫停')
    ex.release()  # The paused pass ended; the next run takes over.
    ex = make(broker, notices=notices)
    run(ex, at(DAY3, 9, 10))
    assert [(r.side, r.shares) for r in broker.sent[2:]] == [('buy', 1000)]
    assert ex.entry_risk['status'] == 'allowed'


def test_profit_after_a_trip_does_not_lift_the_pause(monkeypatch):
    """Latched: a later winning day lowers the current drawdown, but the worst point since the
    last reset still counts until the owner resumes."""
    report = {'status': 'ok', 'anomalies': [],
              'realized_events': {'max_drawdown_twd': '12000', 'current_drawdown_twd': '0',
                                  'max_consecutive_losing_exits': 1, 'current_consecutive_losing_exits': 0}}
    import app.trading.live_performance as lp
    original = lp.build_live_performance
    lp.build_live_performance = lambda *a, **k: report
    try:
        verdict = eg.decide([], [], OWNER, DAY3, '')
    finally:
        lp.build_live_performance = original
    assert verdict['blocked'] and verdict['reasons'] == ['drawdown']


@pytest.mark.parametrize('dd,run_,reasons', [('9999.99', 2, []), ('10000', 2, ['drawdown']),
                                              ('0', 3, ['losing_sessions'])])
def test_thresholds_are_inclusive(dd, run_, reasons, monkeypatch):
    import app.trading.live_performance as lp
    monkeypatch.setattr(lp, 'build_live_performance', lambda *a, **k: {
        'status': 'ok', 'anomalies': [],
        'realized_events': {'max_drawdown_twd': dd, 'max_consecutive_losing_exits': run_}})
    assert eg.decide([], [], OWNER, DAY3, '')['reasons'] == reasons


def test_anomalies_and_unreadable_block_and_cannot_be_reset(monkeypatch):
    import app.trading.live_performance as lp
    monkeypatch.setattr(lp, 'build_live_performance', lambda *a, **k: {
        'status': 'ok', 'anomalies': [{'intent': 'deadbeef', 'code': 'x'}],
        'realized_events': {'max_drawdown_twd': '0', 'max_consecutive_losing_exits': 0}})
    assert eg.decide([], [], OWNER, DAY3, '')['reasons'] == ['partial']
    assert eg.decide([], [], OWNER, DAY3, None)['reasons'] == ['reset_bad', 'partial']
    monkeypatch.setattr(lp, 'build_live_performance', lambda *a, **k: {'status': 'integrity_error'})
    assert eg.decide([], [], OWNER, DAY3, '')['reasons'] == ['unavailable']
    from app.channels import commands
    monkeypatch.setenv('TRADE_OWNER_LINE_ID', OWNER)
    monkeypatch.setenv('TRADE_SIGNING_KEY', KEY)
    assert commands.respond(OWNER, '恢復買進', sent_at=5)['text'].startswith('沒有恢復：目前暫停的原因包含')
    assert commands.respond(OWNER, '恢復買進')['text'].startswith('無法確認這個指令的送出時間')
    assert commands.respond('U' + 'c' * 32, '恢復買進', sent_at=5)['text'] == '目前沒有開放下單。'


def test_gate_failure_blocks_buys_and_the_pass_continues(monkeypatch):
    arm_as('c' * 20, legs=[{'board': 'regular', 'shares': 1000}], shares=1000, notional='940000.00')
    monkeypatch.setattr(eg, 'decide', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom')))
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    assert broker.sent == [] and ex.entry_risk['reasons'] == ['unavailable']
    assert any('不能用 LINE 恢復' in t for _, t, _ in notices)


def test_enforcement_off_records_but_buys(monkeypatch):
    arm_as('d' * 20, legs=[{'board': 'regular', 'shares': 1000}], shares=1000, notional='940000.00')
    monkeypatch.setattr(eg, 'decide', lambda *a, **k: {'blocked': True, 'reasons': ['drawdown']})
    broker = Broker()
    ex = make(broker, env={'TRADE_ENTRY_RISK_ENFORCE': 'false'})
    run(ex, at(DAY1, 9, 0, 5))
    assert len(broker.sent) == 1
    assert ex.entry_risk == {'status': 'allowed', 'enforced': False, 'setting_valid': True, 'would_block': True,
                             'reasons': ['drawdown'], 'frozen_open_orders': None}


def test_reset_record_is_signed(monkeypatch):
    good = eg.sign_reset(KEY, '2026-12-16', 5, '2026-12-17 09:05')
    assert eg.read_reset(good, KEY) == '2026-12-16' and eg.read_reset(None, KEY) == ''
    assert eg.read_reset({**good, 'reset_through': '2026-12-30'}, KEY) is None  # Tampered.
    assert eg.read_reset(good, 'x' * 40) is None
    assert eg.read_reset({**eg.sign_reset(KEY, '20261216', 5, 'x')}, KEY) is None


def test_bad_reset_record_blocks_and_a_new_command_replaces_it(monkeypatch):
    from app.db import put
    notices = []
    losing_round_trip(notices)  # Also has a real drawdown.
    put(eg.RESET_KEY, {'reset_through': '2026-12-16', 'line_ts': 1, 'at': 'x', 'mac': 'forged'})
    broker = Broker()
    arm_as('e' * 20, session=DAY3.isoformat(), legs=[{'board': 'regular', 'shares': 1000}], shares=1000,
           notional='940000.00')
    new_day(broker, DAY3)
    ex = make(broker, notices=notices)
    run(ex, at(DAY3, 9, 0, 5))
    assert broker.sent == [] and ex.entry_risk['reasons'] == ['reset_bad', 'drawdown']
    from app.channels import commands
    from app.services import freshness
    reply = commands.respond(OWNER, '恢復買進', sent_at=real_now(monkeypatch))['text']
    assert reply.startswith('已恢復買進')
    from app.db import get
    assert eg.read_reset(get(eg.RESET_KEY), KEY) >= DAY2.isoformat()


def test_unsettled_earlier_order_blocks_but_frozen_intents_only_count(monkeypatch):
    import app.trading.live_performance as lp
    monkeypatch.setattr(lp, 'build_live_performance', lambda *a, **k: {
        'status': 'ok', 'anomalies': [],
        'realized_events': {'max_drawdown_twd': '0', 'max_consecutive_losing_exits': 0}})
    row = lambda i, state: type('R', (), {'id': i, 'owner': OWNER, 'state': state})()
    order = lambda i, day, state='unknown': type('O', (), {'intent_id': i, 'state': state, 'trade_date': day,
                                                          'filled': 0})()
    verdict = eg.decide([row('f', 'frozen')], [order('f', DAY1.isoformat())], OWNER, DAY3, '')
    assert not verdict['blocked'] and verdict['frozen_open_orders'] == 1
    verdict = eg.decide([row('h', 'holding')], [order('h', DAY2.isoformat())], OWNER, DAY3, '')
    assert verdict['reasons'] == ['unsettled']
    # Today's open orders are normal.
    assert not eg.decide([row('h', 'holding')], [order('h', DAY3.isoformat())], OWNER, DAY3, '')['blocked']


def test_paused_buys_never_stop_sells_or_cancels(monkeypatch):
    arm_as('g' * 20)  # 2000 regular + 350 odd at 940.
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 2000, 940.0)  # The odd leg is not filled: 350 still to buy.
    close(ex, DAY1)
    monkeypatch.setattr(eg, 'decide', lambda *a, **k: {'blocked': True, 'reasons': ['losing_sessions']})
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 2000
    ex = make(broker, notices=notices)
    run(ex, at(DAY2, 9, 0, 5))
    today = broker.sent[2:]
    assert [(r.side, r.board, r.shares) for r in today] == [('sell', 'regular', 2000)]  # No re-buy of the 350.
    assert ex.entry_risk['status'] == 'blocked'


def test_status_shows_the_entry_risk_line(monkeypatch):
    from app.channels import commands
    from app.services import freshness
    monkeypatch.setenv('TRADE_OWNER_LINE_ID', OWNER)
    monkeypatch.setenv('TRADE_SIGNING_KEY', KEY)
    monkeypatch.setattr(freshness, 'local_now', lambda: at(DAY3, 9, 5))
    assert commands.handle(OWNER, '交易狀態').endswith('進場風控：正常')
    losing_round_trip([])
    status = commands.handle(OWNER, '交易狀態')
    assert '進場風控：暫停新買單（已實現損益從高點回落 1 萬元以上' in status and '恢復買進' in status


def test_delayed_resume_cannot_acknowledge_a_later_loss(monkeypatch):
    """A 「恢復買進」 sent before the losing day was settled, and delivered after, only covers
    the days settled when it was sent: the loss still pauses buys."""
    from app.channels import commands
    from app.trading import live_ledger as lg
    losing_round_trip([])
    real_now(monkeypatch)
    _, intents, orders = lg.snapshot()
    sell = next(o for o in orders if o.side == 'sell')
    before_settle = int(sell.updated_at * 1000) - 1
    reply = commands.respond(OWNER, '恢復買進', sent_at=before_settle)['text']
    assert reply.startswith(f'已記錄恢復（算到 {DAY1.isoformat()}），但目前仍然暫停')
    rows = list(intents.values())
    after = int(max(o.updated_at for o in orders) * 1000) + 1
    assert eg.reset_through_for(after, rows, orders, OWNER) >= DAY2.isoformat()
    from datetime import datetime, timedelta
    from app.services.freshness import TAIPEI
    future = int((datetime.now(TAIPEI) + timedelta(minutes=5)).timestamp() * 1000)
    assert commands.respond(OWNER, '恢復買進', sent_at=future)['text'].startswith('這個指令的送出時間不對')


def test_bad_record_on_an_empty_ledger_can_be_replaced(monkeypatch):
    from app.db import get, put
    from app.channels import commands
    from app.services import freshness
    put(eg.RESET_KEY, {'reset_through': '2026-12-16', 'line_ts': 1, 'at': 'x', 'mac': '壞' * 64})  # Non-ASCII.
    assert eg.read_reset(get(eg.RESET_KEY), KEY) is None
    monkeypatch.setenv('TRADE_OWNER_LINE_ID', OWNER)
    monkeypatch.setenv('TRADE_SIGNING_KEY', KEY)
    assert commands.respond(OWNER, '恢復買進', sent_at=real_now(monkeypatch))['text'].startswith('已恢復買進')
    assert eg.read_reset(get(eg.RESET_KEY), KEY) is not None


def test_failed_pause_notice_does_not_stop_the_pass(monkeypatch):
    arm_as('h' * 20)
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 2000, 940.0)
    close(ex, DAY1)
    monkeypatch.setattr(eg, 'decide', lambda *a, **k: {'blocked': True, 'reasons': ['drawdown']})
    real = ledger.notify
    monkeypatch.setattr(ledger, 'notify', lambda event, owner, text: (_ for _ in ()).throw(RuntimeError('db'))
                        if event.startswith('entry_risk:') else real(event, owner, text))
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 2000
    ex = make(broker)
    run(ex, at(DAY2, 9, 0, 5))
    assert [(r.side, r.shares) for r in broker.sent[2:]] == [('sell', 2000)]


def test_resume_before_the_last_send_time_does_not_cover_that_day():
    """Sent at 08:30 with no order yet today: today's later sells (and losses) still count."""
    assert eg.reset_through_for(int(at(DAY3, 8, 30).timestamp() * 1000), [], [], OWNER) == DAY2.isoformat()
    assert eg.reset_through_for(int(at(DAY3, 13, 19).timestamp() * 1000), [], [], OWNER) == DAY2.isoformat()
    assert eg.reset_through_for(int(at(DAY3, 13, 20).timestamp() * 1000), [], [], OWNER) == DAY3.isoformat()


def test_last_send_matches_the_executor():
    from app.trading import live_executor as lx
    assert eg.LAST_SEND == (lx.LAST_SEND.hour, lx.LAST_SEND.minute)


def test_three_losing_sessions_block_buys_end_to_end_and_resume_lifts_it(monkeypatch):
    """Clean-room ledger: small odd-lot losses on three sessions (well under the 10,000 drawdown)
    pause new buys on the next session, a held position still sells, and 「恢復買進」 lifts it."""
    DAY5 = DAY4 + timedelta(days=3)  # Fri -> Mon.
    notices = []
    odd = dict(buy_price='940.00', legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    ids = ['c' * 20, 'd' * 20, 'e' * 20, 'f' * 20]
    for i in ids:
        arm_as(i, sell_price='900.00', **odd)
    broker = Broker()
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    assert len(broker.sent) == 4
    for req in broker.sent:
        broker.fill(req, 10, 940.0)
    close(ex, DAY1)
    for n, day in enumerate((DAY2, DAY3, DAY4)):  # One losing exit per session.
        new_day(broker, day)
        broker.store['StkStoreList'][0].update(TradingQty=10 * (4 - n), OddTradingQty=10 * (4 - n))
        ex = make(broker, notices=notices)
        mark = len(broker.sent)
        run(ex, at(day, 9, 0, 5))
        sells = [r for r in broker.sent[mark:] if r.side == 'sell']
        broker.fill(sells[0], 10, 900.0)
        close(ex, day)
    assert [ledger.get_intent(i).state for i in ids] == ['done', 'done', 'done', 'holding']

    arm_as('g' * 20, session=DAY5.isoformat(), buy_price='850.00', sell_price='990.00',
           legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='8500.00')
    new_day(broker, DAY5)
    broker.store['StkStoreList'][0].update(TradingQty=10, OddTradingQty=10)
    before = len(broker.sent)
    ex = make(broker, notices=notices)
    run(ex, at(DAY5, 9, 0, 5))
    sent = broker.sent[before:]
    assert [r.side for r in sent] == ['sell']  # The last holding still sells; the new buy waits.
    assert ex.entry_risk['status'] == 'blocked' and ex.entry_risk['reasons'] == ['losing_sessions']
    assert ledger.get_intent('g' * 20).state == 'active'
    assert any(k.startswith('entry_risk:') for _, _, k in notices)
    broker.fill(sent[0], 10, 900.0)
    close(ex, DAY5)

    # 「恢復買進」 after DAY5 settled (sent in real time, later than DAY5); the next session buys.
    from app.channels import commands
    stamp = real_now(monkeypatch)
    assert commands.respond(OWNER, '恢復買進', sent_at=stamp)['text'].startswith('已恢復買進')
    DAY6 = DAY5 + timedelta(days=1)
    new_day(broker, DAY6)
    broker.store['StkStoreList'][0].update(TradingQty=0, OddTradingQty=0)
    ex = make(broker, notices=notices)
    run(ex, at(DAY6, 9, 0, 5))
    assert [(r.side, r.shares) for r in broker.sent[before + 1:]] == [('buy', 10)]
    assert ex.entry_risk['status'] == 'allowed'
