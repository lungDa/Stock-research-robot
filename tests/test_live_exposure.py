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
    return ex.total(*ledger.snapshot()[1:])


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



# -- Only the owner's confirmation gives an ended order's room back (2026-12-31) ----------------
def line(monkeypatch, text, day, user=OWNER):
    from app.channels import commands
    monkeypatch.setenv('TRADE_OWNER_LINE_ID', OWNER)
    monkeypatch.setenv('TRADE_SIGNING_KEY', KEY)
    monkeypatch.setattr('app.services.freshness.local_now', lambda: at(day, 8, 0))
    return commands.respond(user, text)['text']


@pytest.mark.parametrize('store', [{'StkStoreList': []}, {}, None])
def test_an_empty_inventory_reply_releases_nothing(store):
    """An empty list may be a cut-off reply: it used to free every ended order's room."""
    broker = Broker()
    held_then_next_day(broker, Decimal('10000'))
    assert ledger.move_intent(ledger.get_intent('a' * 20), state='cancelled', reason='owner_cancel')
    broker.store = store
    run(make(broker, cap=Decimal('10000')), at(DAY2, 9, 0, 5))
    assert len(buys(broker)) == 1


def test_owner_releases_an_ended_order_in_two_steps(monkeypatch):
    broker = Broker()
    cap = Decimal('10000')
    held_then_next_day(broker, cap)
    assert '還在進行中' in line(monkeypatch, '確認釋放 aaaaaaaa', DAY2) and total() == Decimal('9400')
    assert ledger.move_intent(ledger.get_intent('a' * 20), state='cancelled', reason='owner_cancel')
    assert '・2330 最多 10 股、9,400 元：釋放 aaaaaaaa' in line(monkeypatch, '交易狀態', DAY2)
    ask = line(monkeypatch, '釋放 aaaaaaaa', DAY2)
    assert '確認釋放 aaaaaaaa' in ask and '9,400 元' in ask
    executor = make(broker, cap=cap)
    run(executor, at(DAY2, 9, 0, 5))
    assert len(buys(broker)) == 1                       # Asking alone releases nothing.
    assert line(monkeypatch, '確認釋放 aaaaaaaa', DAY2, user='U' + 'c' * 32) == '目前沒有開放下單。'
    done = line(monkeypatch, '確認釋放 AAAAAAAA', DAY2)
    assert done.startswith('已釋放舊單') and '：0 / 上限' in done
    assert '已經釋放過' in line(monkeypatch, '確認釋放 aaaaaaaa', DAY2)
    run(executor, at(DAY2, 9, 1))
    assert len(buys(broker)) == 2


def test_an_order_of_today_cannot_be_released_until_tomorrow(monkeypatch):
    card('a')
    run(make(Broker(), cap=Decimal('10000')), at(DAY1, 9, 0, 5))
    assert ledger.move_intent(ledger.get_intent('a' * 20), state='frozen', reason='test')
    assert '明天才能釋放' in line(monkeypatch, '確認釋放 aaaaaaaa', DAY1)
    assert line(monkeypatch, '確認釋放 aaaaaaaa', DAY2).startswith('已釋放')


@pytest.mark.parametrize('damage', ['mac', 'other_order', 'not_a_dict'])
def test_a_changed_release_counts_the_cost_again(monkeypatch, damage):
    from app.db import get, put
    from app.trading import live_release as rel
    for name in 'ab':
        card(name)
    run(make(Broker()), at(DAY1, 9, 0, 5))
    for name in 'ab':
        assert ledger.move_intent(ledger.get_intent(name * 20), state='frozen', reason='test')
    assert line(monkeypatch, '確認釋放 aaaaaaaa', DAY2).startswith('已釋放')
    intents, orders = ledger.snapshot()[1:]
    assert ex.total(intents, orders, rel.read_freed(KEY, intents, orders)) == Decimal('9400')
    entry = get(rel.KEY)['a' * 20]
    put(rel.KEY, {'mac': {'a' * 20: {**entry, 'mac': '0' * 64}}, 'other_order': {'b' * 20: entry},
                  'not_a_dict': ['a' * 20]}[damage])
    assert ex.total(intents, orders, rel.read_freed(KEY, intents, orders)) == Decimal('18800')
