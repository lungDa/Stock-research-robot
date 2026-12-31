"""Item 26: the owner's 100,000 TWD cap on the system's total holding cost (fake broker, test ledger)."""
from datetime import timedelta
from decimal import Decimal

import pytest

from app.trading import live_executor as lx
from app.trading import live_exposure as ex
from app.trading import live_ledger as ledger
from tests import test_live_executor as base
from tests.test_live_executor import DAY1, DAY2, KEY, OWNER, Broker, at, close, intent, new_day, run
from tests.test_live_executor_scenarios import drop_lease

release_leases = base.release_leases
signing_key = base.signing_key
CAP = ex.MAX_HOLDING_COST
LIMITS = {'SPARK_MAX_SHARES_PER_ORDER': '1000', 'SPARK_MAX_NOTIONAL_PER_ORDER': '10000',
          'SPARK_MAX_ORDERS_PER_DAY': '30', 'SPARK_MAX_NOTIONAL_PER_DAY': '20000'}   # The owner's real limits.


def make(broker, notices=None, cap=CAP, env=LIMITS):
    return base.make(broker, env=env, notices=notices, max_holding=cap)


def card(name, day=DAY1, shares=10, buy='940.00', **kw):
    key = (name * 20)[:20]
    values = {**dict(session=day.isoformat(), buy_price=buy, shares=shares, notional=f'{Decimal(buy) * shares:.2f}',
                     legs=[{'board': 'odd', 'shares': shares}]), **kw}
    assert ledger.create_intent(KEY, key, OWNER, intent(**values), now=1_765_000_000)
    return key


def buys(broker):
    return [r for r in broker.sent if r.side == 'buy' and r.action == 'new']


def total():
    return ex.total(*ledger.snapshot()[1:], '2026-12-15')


def bought(broker, executor, day, price=940.0):
    for r in buys(broker):
        row = next((o for o in broker.orders if o['BasketNo'] == r.request_id), None)
        if row and not row['OkQty']:
            broker.fill(r, r.shares, price)
    close(executor, day)


def test_the_executor_uses_the_owners_cap_by_default():
    assert CAP == Decimal('100000') and lx.Executor(Broker(), env={}).max_holding == CAP


def test_twenty_days_of_buying_stop_at_the_cap():
    """The probe that reached 376,000 TWD with no rule firing now stays within 100,000."""
    broker, notices = Broker(), []
    days = [d for d in (DAY1 + timedelta(days=i) for i in range(28)) if d.weekday() < 5]
    for n, day in enumerate(days):
        new_day(broker, day)
        broker.orders, broker.trades = [], []
        held = sum(i.bought - i.sold for i in ledger.snapshot()[1].values())
        broker.store['StkStoreList'][0].update(TradingQty=held, OddTradingQty=held, StockQty=held)
        for j in 'ab':
            card(f'{n:02d}{j}', day, sell_price='2000.00')
        executor = make(broker, notices)
        run(executor, at(day, 9, 0, 5))
        bought(broker, executor, day)
        assert total() <= CAP
    assert len(days) == 20 and total() == Decimal('94000')     # Ten buys of 9,400; an eleventh would pass it.
    assert any('總持倉成本上限 100,000 元' in text for _, text, _ in notices)
    assert not any(i.state == 'frozen' for i in ledger.snapshot()[1].values())


@pytest.mark.parametrize('cap, sent', [('9400', 1), ('9399.99', 0)])
def test_exactly_at_the_cap_is_allowed(cap, sent):
    card('a')
    broker = Broker()
    run(make(broker, cap=Decimal(cap)), at(DAY1, 9, 0, 5))
    assert len(buys(broker)) == sent


def test_both_boards_of_one_order_count_together():
    card('a', shares=1010, buy='9.00', sell_price='10.00',
         legs=[{'board': 'regular', 'shares': 1000}, {'board': 'odd', 'shares': 10}])
    broker = Broker()
    broker.band = {'limit_up': 9.9, 'limit_down': 8.1}
    run(make(broker, cap=Decimal('9050')), at(DAY1, 9, 0, 5))   # The lots alone would fit.
    assert buys(broker) == []


def test_two_orders_competing_for_the_last_room():
    card('a')
    card('b')
    broker = Broker()
    executor = make(broker, cap=Decimal('10000'))
    for minute in (0, 1, 2):
        run(executor, at(DAY1, 9, minute, 5))
    assert len(buys(broker)) == 1


def test_an_unclear_buy_keeps_its_room_after_a_restart():
    from app.providers import yuanta_spark as ys
    card('a')
    broker = Broker()
    broker.outcome = lambda request: ys.OrderOutcome('unknown', 'reply_failed')
    run(make(broker, cap=Decimal('10000')), at(DAY1, 9, 0, 5))
    broker.outcome = None
    drop_lease()
    card('b')
    run(make(broker, cap=Decimal('10000')), at(DAY1, 9, 5))
    assert len(buys(broker)) == 1 and total() == Decimal('9400')


def held_then_next_day(broker, cap):
    card('a', sell_price='990.00')
    executor = make(broker, cap=cap)
    run(executor, at(DAY1, 9, 0, 5))
    bought(broker, executor, DAY1)
    new_day(broker, DAY2)
    card('b', DAY2)
    broker.store['StkStoreList'][0].update(TradingQty=10, OddTradingQty=10, StockQty=10)


def test_sells_go_out_at_the_cap_and_only_a_settled_sell_makes_room():
    broker = Broker()
    cap = Decimal('10000')
    held_then_next_day(broker, cap)
    executor = make(broker, cap=cap)
    run(executor, at(DAY2, 9, 0, 5))
    sells = [r for r in broker.sent if r.side == 'sell']
    assert len(sells) == 1 and len(buys(broker)) == 1
    broker.fill(sells[0], 4, 990.0)
    run(executor, at(DAY2, 9, 5))
    assert len(buys(broker)) == 1 and total() == Decimal('9400')
    close(executor, DAY2)
    assert total() == Decimal('5640')          # 6 of 10 shares left, at cost (not at the sell price).


@pytest.mark.parametrize('in_account, sent', [(10, 1), (0, 2), (None, 1)])
def test_shares_of_a_cancelled_order_count_until_they_leave_the_account(in_account, sent):
    broker = Broker()
    cap = Decimal('10000')
    held_then_next_day(broker, cap)
    row = ledger.get_intent('a' * 20)
    assert ledger.move_intent(row, state='cancelled', reason='owner_cancel')
    if in_account is None:
        broker.store = {}                       # Unreadable inventory releases nothing.
    else:
        broker.store['StkStoreList'][0].update(TradingQty=in_account, StockQty=in_account)
    run(make(broker, cap=cap), at(DAY2, 9, 0, 5))
    assert len(buys(broker)) == sent


def test_cap_is_checked_again_right_before_the_send(monkeypatch):
    card('a')
    broker = Broker()
    executor = make(broker, cap=Decimal('10000'))
    broker.before_send = lambda request: setattr(executor, 'max_holding', Decimal('9000'))
    run(executor, at(DAY1, 9, 0, 5))
    assert broker.sent == []


def test_status_shows_the_cap(monkeypatch):
    from app.channels import commands
    monkeypatch.setenv('TRADE_OWNER_LINE_ID', OWNER)
    monkeypatch.setenv('TRADE_SIGNING_KEY', KEY)
    assert '0 / 上限 100,000 元' in commands.kill_command(OWNER, '交易狀態')


# -- Codex review round 2 (2026-12-31): ways around the cap ---------------------------------
def test_cancelled_partial_fill_keeps_its_full_room_until_settled():
    card('a')
    broker = Broker()
    executor = make(broker, cap=Decimal('10000'))
    run(executor, at(DAY1, 9, 0, 5))
    ledger.request_cancel('a' * 20, OWNER)
    broker.orders[0].update(OrderStatus=30, OkQty=6)   # Gone at the broker; the trade rows are still missing.
    card('b')
    run(executor, at(DAY1, 9, 5))
    assert len(buys(broker)) == 1 and total() == Decimal('9400')


def test_todays_buy_of_a_frozen_order_is_never_released_by_the_inventory():
    card('a')
    broker = Broker()
    executor = make(broker, cap=Decimal('10000'))
    run(executor, at(DAY1, 9, 0, 5))
    assert ledger.move_intent(ledger.get_intent('a' * 20), state='frozen', reason='test')
    broker.store['StkStoreList'][0].update(TradingQty=0, StockQty=0)   # Not filled (yet).
    card('b')
    run(executor, at(DAY1, 9, 5))
    assert len(buys(broker)) == 1
    drop_lease()
    new_day(broker, DAY2)                                              # A day order: gone, and never filled.
    broker.orders = []
    run(make(broker, cap=Decimal('10000')), at(DAY2, 9, 0, 5))
    assert len(buys(broker)) == 2


@pytest.mark.parametrize('stock, sent', [(10, 1), (0, 2), (None, 1)])
def test_shares_in_a_resting_app_sell_are_not_released(stock, sent):
    broker = Broker()
    cap = Decimal('10000')
    held_then_next_day(broker, cap)
    assert ledger.move_intent(ledger.get_intent('a' * 20), state='cancelled', reason='owner_cancel')
    broker.store['StkStoreList'][0].update(TradingQty=0, StockQty=stock)
    run(make(broker, cap=cap), at(DAY2, 9, 0, 5))
    assert len(buys(broker)) == sent


def test_release_keeps_the_dearest_lots():
    lots = {'2330': [(100, Decimal('6000')), (100, Decimal('10000'))]}
    assert ex.released(lots, lambda symbol: 100) == Decimal('6000')
    assert ex.released(lots, lambda symbol: 0) == Decimal('16000')
    assert ex.released(lots, lambda symbol: None) == 0


def test_a_failed_inventory_read_does_not_come_before_a_cancel():
    broker = Broker()
    cap = Decimal('10000')
    held_then_next_day(broker, cap)
    assert ledger.move_intent(ledger.get_intent('a' * 20), state='cancelled', reason='owner_cancel')
    executor = make(broker, cap=Decimal('100000'))
    run(executor, at(DAY2, 9, 0, 5))
    card('a2', DAY2)
    ledger.request_cancel('b' * 20, OWNER)
    executor.max_holding = cap
    broker.store_summary = lambda: (_ for _ in ()).throw(ConnectionError())
    with pytest.raises(ConnectionError):
        run(executor, at(DAY2, 9, 1))
    assert [r.action for r in broker.sent][-1] == 'cancel'


# -- Codex review round 3 (2026-12-31) ---------------------------------------------------------
def test_nothing_is_released_while_a_live_order_holds_the_same_stock():
    """Which shares were sold in the App cannot be told apart, so the dearer ended ones stay counted."""
    broker = Broker()
    held_then_next_day(broker, Decimal('100000'))        # 'a' bought on DAY1; make 'c' a live holding too.
    row = ledger.get_intent('a' * 20)
    assert ledger.move_intent(row, state='cancelled', reason='owner_cancel')
    executor = make(broker, cap=Decimal('100000'))
    run(executor, at(DAY2, 9, 0, 5))
    bought(broker, executor, DAY2)
    assert ledger.get_intent('b' * 20).state == 'holding'
    drop_lease()
    day3 = base.DAY3
    new_day(broker, day3)
    broker.orders, broker.trades = [], []
    broker.store['StkStoreList'][0].update(TradingQty=10, OddTradingQty=10, StockQty=10)  # 10 of 20 sold in the App.
    card('c', day3)
    run(make(broker, cap=Decimal('20000')), at(day3, 9, 0, 5))
    assert len(buys(broker)) == 2


def test_a_failed_inventory_read_for_a_buy_does_not_come_before_another_orders_sell():
    broker = Broker()
    card('h', sell_price='990.00')
    card('e', symbol='2317')
    executor = make(broker, cap=Decimal('100000'))
    run(executor, at(DAY1, 9, 0, 5))
    bought(broker, executor, DAY1)
    assert ledger.move_intent(ledger.get_intent('e' * 20), state='cancelled', reason='owner_cancel')
    drop_lease()
    new_day(broker, DAY2)
    broker.orders, broker.trades = [], []
    broker.store['StkStoreList'][0].update(TradingQty=10, OddTradingQty=10, StockQty=10)
    # An older buy that needs the inventory, listed before the holding order.
    assert ledger.create_intent(KEY, 'z' * 20, OWNER, intent(
        session=DAY2.isoformat(), shares=10, notional='9400.00', legs=[{'board': 'odd', 'shares': 10}]), now=1_764_000_000)
    real, calls = broker.store_summary, []

    def first_only():
        calls.append(1)
        if len(calls) > 1:                      # The sell's own read works, the cap's read fails.
            raise ConnectionError()
        return real()
    broker.store_summary = first_only
    with pytest.raises(ConnectionError):
        run(make(broker, cap=Decimal('20000')), at(DAY2, 9, 0, 5))
    assert [r.side for r in broker.sent][-1] == 'sell'


@pytest.mark.parametrize('bad', [{'TradeKind': None}, {'StkCode': None}, {'TradingQty': None}, {'StockQty': 'x'}])
def test_an_unreadable_inventory_row_releases_nothing(bad):
    broker = Broker()
    cap = Decimal('10000')
    held_then_next_day(broker, cap)
    assert ledger.move_intent(ledger.get_intent('a' * 20), state='cancelled', reason='owner_cancel')
    broker.store['StkStoreList'][0].update({'TradingQty': 0, 'StockQty': 0, **bad})
    run(make(broker, cap=cap), at(DAY2, 9, 0, 5))
    assert len(buys(broker)) == 1
