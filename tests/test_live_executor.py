"""Live LINE-card order executor against a fake broker (no SDK, nothing sent anywhere)."""
import json
from datetime import date, timedelta, datetime
from decimal import Decimal

import pytest

from app.providers import yuanta_spark as ys
from app.providers import yuanta_spark_orders as so
from app.services.freshness import TAIPEI
from app.trading import live_executor as lx
from app.trading import live_ledger as ledger

KEY = 'k' * 40
OWNER = 'U' + 'a' * 32
ACCOUNT = 'S981R1234567'
DAY1, DAY2, DAY3 = date(2026, 12, 15), date(2026, 12, 16), date(2026, 12, 17)  # Tue, Wed, Thu


def at(day, h, m, s=0):
    return datetime(day.year, day.month, day.day, h, m, s, tzinfo=TAIPEI)


def intent(**kw):
    base = {'version': 5, 'symbol': '2330', 'kind': 'STOCK', 'market': 'TW', 'session': DAY1.isoformat(),
            'buy_price': '940.00', 'sell_price': '990.00', 'shares': 2350, 'notional': '2209000.00',
            'legs': [{'board': 'regular', 'shares': 2000}, {'board': 'odd', 'shares': 350}],
            'sell_gain_pct': None, 'max_notional': '3000000.00', 'buy_rule': 'until_filled'}
    base.update(kw)
    return base


class Broker:
    def __init__(self):
        self.settings = type('S', (), {'account': ACCOUNT, 'environment': 'PROD'})()
        self.sent = []
        self.orders = []      # StkOrderList rows
        self.trades = []      # StkTradeList rows
        self.store = {'StkStoreList': [{'StkCode': '2330', 'TradeKind': 0, 'TradingQty': 0, 'OddTradingQty': 999,
                                        'StockQty': 0, 'LotSize': 1000}]}
        self.lots = []        # UnGainLossDetailList rows: every fill, by trade date
        self.band = {'limit_up': 1034.0, 'limit_down': 846.0}
        self.outcome = None   # override: callable(request) -> OrderOutcome
        self.counter = 0
        self.today = DAY1
        self.before_send = None  # callable(request), runs inside the provider before the last check

    def watchlist(self, symbols):
        return {s: dict(self.band) for s in symbols}, 0

    def order_trade_report(self):
        return {'StkOrderList': list(self.orders), 'StkTradeList': list(self.trades)}

    def unrealized_detail(self, symbol):
        return {'UnGainLossDetailList': [r for r in self.lots if r['StkCode'] == symbol.split('.')[0]]}

    def store_summary(self):
        return self.store

    def place_stock_order(self, request, *, limits, usage, instrument, trading_day, market='TW', original=None,
                          confirmed=frozenset(), guard=None):
        if self.before_send:
            self.before_send(request)
        if guard is not None and not guard():
            raise so.OrderHalted()
        band = so.PriceBand(request.symbol, self.today, Decimal(str(self.band['limit_down'])),
                            Decimal(str(self.band['limit_up']))) if request.action == 'new' else None
        so.validate(request, limits=limits, band=band, usage=usage, now=at(self.today, 10, 0), account=ACCOUNT,
                    instrument=instrument, trading_day=trading_day, original=original, production=True,
                    confirmed=confirmed)
        self.sent.append(request)
        if self.outcome:
            return self.outcome(request)
        self.counter += 1
        number = f'A{self.counter:04d}'
        if request.action == 'new':
            self.orders.append({'TradeDate': {'ushtYear': self.today.year, 'bytMon': self.today.month,
                                              'bytDay': self.today.day},
                                'BasketNo': request.request_id, 'OrderNo': number, 'CompanyNo': request.symbol,
                                'Account': ACCOUNT, 'OrderType': 0, 'MarketNo': 'TWSE',
                                'BS': 'B' if request.side == 'buy' else 'S',
                                'APCode': 0 if request.board == 'regular' else 4, 'Price': float(request.price),
                                'OR_QTY': request.shares, 'OkQty': 0, 'OrderStatus': 20})
        return ys.OrderOutcome('accepted', '', number)

    def fill(self, request, shares, price):
        row = next(o for o in self.orders if o['BasketNo'] == request.request_id)
        row['OkQty'] += shares
        if row['BS'] == 'B':
            self.lots.append({'StkCode': row['CompanyNo'], 'TradeKind': 0, 'StockQty': shares, 'Price': price,
                              'TradeDate': f'{self.today:%Y/%m/%d}'})
        self.trades.append({'OrderNo': row['OrderNo'], 'CompanyNo': row['CompanyNo'], 'OkQty': shares,
                            'Account': ACCOUNT, 'BS': row['BS'], 'OrderType': 0, 'MarketNo': 'TWSE', 'OPrice': row['Price'],
                            'SPrice': price, 'DateTime': at(self.today, 10, 30).isoformat()})


def make(broker, env=None, notices=None, max_holding=Decimal('1000000000')):
    env = {'TRADE_SIGNING_KEY': KEY, 'TRADE_OWNER_LINE_ID': OWNER, 'SPARK_MAX_SHARES_PER_ORDER': '2000',
           'SPARK_MAX_NOTIONAL_PER_ORDER': '3000000', 'SPARK_MAX_ORDERS_PER_DAY': '5',
           'SPARK_MAX_NOTIONAL_PER_DAY': '5000000', **(env or {})}
    sink = notices if notices is not None else []
    ex = lx.Executor(broker, env=env, is_session=lambda day: day.weekday() < 5,
                     notify_send=lambda owner, text, key: sink.append((owner, text, key)),
                     max_holding=max_holding)
    return ex


@pytest.fixture(autouse=True)
def release_leases():
    yield
    from app.db import Session, Lease
    with Session.begin() as s:
        s.query(Lease).delete()


@pytest.fixture(autouse=True)
def signing_key():
    ledger.use_key(KEY)
    yield
    ledger.use_key(None)


def arm(**kw):
    assert ledger.create_intent(KEY, 'i' * 20, OWNER, intent(**kw), now=1_765_000_000)
    return ledger.get_intent('i' * 20)


def run(executor, when, mono=None):
    executor.clock = lambda: when
    executor.step(when, mono if mono is not None else when.timestamp())


def close(executor, day):
    """After-close passes: fills unchanged for 10 minutes settle the day; at 14:15 anything unsettled freezes."""
    for when in (at(day, 13, 40), at(day, 13, 50), at(day, 14, 15)):
        run(executor, when)


def new_day(broker, day):
    from app.db import Session, Lease
    with Session.begin() as s:  # Yesterday's executor is long gone; its lease expired.
        s.query(Lease).delete()
    broker.today = day
    broker.orders, broker.trades = [], []


def test_full_lifecycle_buy_then_sell_from_next_session():
    arm()
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 8, 50))
    assert broker.sent == []  # Before 09:00 nothing is sent.
    run(ex, at(DAY1, 9, 0, 5))
    assert [(r.side, r.board, r.shares, r.price) for r in broker.sent] == [
        ('buy', 'regular', 2000, Decimal('940.00')), ('buy', 'odd', 350, Decimal('940.00'))]
    run(ex, at(DAY1, 9, 1))
    assert len(broker.sent) == 2  # Never twice.
    broker.fill(broker.sent[0], 2000, 939.0)
    broker.fill(broker.sent[1], 100, 940.0)
    close(ex, DAY1)
    row = ledger.get_intent('i' * 20)
    assert row.state == 'holding' and row.bought == 2100 and Decimal(row.cost) == Decimal('1972000')
    assert row.reconciled_through == DAY1.isoformat()
    # Buy day: no sell at all.
    assert all(r.side == 'buy' for r in broker.sent)

    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 5000  # Includes older holdings.
    ex2 = make(broker, notices=notices)
    run(ex2, at(DAY2, 9, 0, 5))
    sells = [r for r in broker.sent if r.side == 'sell']
    assert [(r.board, r.shares, r.price) for r in sells] == [('regular', 2000, Decimal('990.00')),
                                                             ('odd', 100, Decimal('990.00'))]
    rebuy = broker.sent[-1]  # The 250 odd-lot shares not bought yesterday are placed again.
    assert (rebuy.side, rebuy.board, rebuy.shares, rebuy.price) == ('buy', 'odd', 250, Decimal('940.00'))
    run(ex2, at(DAY2, 9, 5))
    assert len([r for r in broker.sent if r.side == 'sell']) == 2 and len(broker.sent) == 5
    broker.fill(sells[0], 2000, 990.0)
    broker.fill(sells[1], 100, 991.0)
    close(ex2, DAY2)
    row = ledger.get_intent('i' * 20)
    assert row.state == 'holding' and row.sold == 2100  # Still buying the last 250.
    assert any('沒買到的 250 股下個交易日開盤繼續' in t for _, t, _ in notices)
    new_day(broker, DAY3)
    ex3 = make(broker, notices=notices)
    run(ex3, at(DAY3, 9, 0, 5))
    rebuy = broker.sent[-1]
    assert (rebuy.side, rebuy.shares) == ('buy', 250) and len(broker.sent) == 6  # Nothing left to sell today.
    broker.fill(rebuy, 250, 940.0)
    close(ex3, DAY3)
    row = ledger.get_intent('i' * 20)
    assert row.state == 'holding' and row.bought == 2350
    new_day(broker, DAY3 + timedelta(days=1))
    broker.store['StkStoreList'][0]['TradingQty'] = 250
    ex4 = make(broker, notices=notices)
    run(ex4, at(DAY3 + timedelta(days=1), 9, 0, 5))
    last = broker.sent[-1]
    assert (last.side, last.board, last.shares) == ('sell', 'odd', 250) and len(broker.sent) == 7
    broker.fill(last, 250, 990.0)
    close(ex4, DAY3 + timedelta(days=1))
    assert ledger.get_intent('i' * 20).state == 'done'
    texts = [t for _, t, _ in notices]
    assert any('已全部賣出 2350 股' in t for t in texts) and any('委託書號' in t for t in texts)
    assert len({k for _, _, k in notices}) == len(notices)  # Each notice once.


@pytest.mark.parametrize('sell_price', ['990.00', None])  # None: the card had only the gain%.
def test_partial_sell_is_replaced_next_day_with_gain_target(sell_price):
    arm(sell_price=sell_price, sell_gain_pct='3.00', legs=[{'board': 'regular', 'shares': 1000}], shares=1000, notional='940000.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 1000, 930.0)
    close(ex, DAY1)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 1000
    ex = make(broker)
    run(ex, at(DAY2, 9, 0, 5))
    sell = broker.sent[-1]
    # 930 * 1.03 = 957.9 -> next tick (1.0 above 500) = 958, below the 990 sell price.
    assert sell.side == 'sell' and sell.price == Decimal('958') and sell.shares == 1000
    close(ex, DAY2)
    assert ledger.get_intent('i' * 20).state == 'holding'
    new_day(broker, DAY3)
    ex = make(broker)
    run(ex, at(DAY3, 9, 0, 5))
    assert broker.sent[-1].side == 'sell' and broker.sent[-1].trade_date is None and len(broker.sent) == 3


def test_no_sell_target_at_all_sends_no_sell():
    arm(sell_price=None, sell_gain_pct=None, legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 10, 940.0)
    close(ex, DAY1)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 10
    run(make(broker), at(DAY2, 9, 0, 5))
    assert [r.side for r in broker.sent] == ['buy']
    assert ledger.get_intent('i' * 20).state == 'frozen'


def test_target_above_limit_up_skips_the_day():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00', sell_price='1100.00')
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 10, 940.0)
    close(ex, DAY1)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 10
    ex = make(broker, notices=notices)
    run(ex, at(DAY2, 9, 0, 5))
    assert [r.side for r in broker.sent] == ['buy']
    assert any('高於今日漲停' in t for _, t, _ in notices)
    close(ex, DAY2)
    assert ledger.get_intent('i' * 20).state == 'holding'  # Tries again tomorrow.


def test_preflight_failure_sends_no_leg_and_skips_the_day_with_a_notice():
    arm()
    broker = Broker()
    notices = []
    ex = make(broker, env={'SPARK_MAX_SHARES_PER_ORDER': '1000'}, notices=notices)  # Regular leg 2000 > cap.
    run(ex, at(DAY1, 9, 0, 5))
    assert broker.sent == [] and ledger.get_intent('i' * 20).state == 'active'
    assert [key for _, _, key in notices if 'buylimit' in key] == [f"{'i' * 20}:buylimit:{DAY1.isoformat()}"]
    run(ex, at(DAY1, 9, 1), mono=at(DAY1, 9, 1).timestamp() + 100)
    assert broker.sent == [] and len([1 for _, _, key in notices if 'buylimit' in key]) == 1


def test_bad_signature_and_wrong_owner_freeze():
    row = arm()
    from app.db import Session
    with Session.begin() as s:
        s.get(ledger.LiveIntent, row.id).payload = ledger.canonical(intent(shares=99999))
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    assert broker.sent == [] and ex.counters.halted == 1  # Changed row: everything stops.
    assert ledger.manifest_problem() == 'row_changed'


def test_kill_switch_blocks_new_orders():
    from app.db import put
    arm()
    put('trade:kill', True)
    broker = Broker()
    run(make(broker), at(DAY1, 9, 0, 5))
    assert broker.sent == []


def test_unknown_send_is_never_resent_and_freezes_if_not_in_report():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    broker.outcome = lambda request: ys.OrderOutcome('unknown', 'reply_failed')
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    run(ex, at(DAY1, 9, 1), mono=at(DAY1, 9, 1).timestamp() + 100)
    assert len(broker.sent) == 1
    close(ex, DAY1)
    assert ledger.get_intent('i' * 20).reason == 'order_unresolved'


def test_unknown_send_found_in_report_by_basket_is_accepted():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)

    def lost(request):
        broker.outcome = None
        broker.counter += 1
        broker.orders.append({'TradeDate': {'ushtYear': 2026, 'bytMon': 12, 'bytDay': 15},
                              'BasketNo': request.request_id, 'OrderNo': 'B0001', 'CompanyNo': '2330', 'BS': 'B',
                              'Account': ACCOUNT, 'OrderType': 0, 'MarketNo': 'TWSE', 'APCode': 99, 'Price': 940.0, 'OR_QTY': 10, 'OkQty': 10, 'OrderStatus': 20})
        broker.trades.append({'OrderNo': 'B0001', 'CompanyNo': '2330', 'OkQty': 10, 'SPrice': 939.5,
                              'Account': ACCOUNT, 'BS': 'B', 'OrderType': 0, 'MarketNo': 'TWSEODD', 'OPrice': 940.0,
                              'DateTime': at(DAY1, 9, 0, 1).isoformat()})
        return ys.OrderOutcome('unknown', 'reply_failed')
    broker.outcome = lost
    run(ex, at(DAY1, 9, 0, 5))
    close(ex, DAY1)
    row = ledger.get_intent('i' * 20)
    assert row.state == 'holding' and row.bought == 10 and Decimal(row.cost) == Decimal('9395')


@pytest.mark.parametrize('field,value,code', [('OR_QTY', 1, 'report_quantity'), ('APCode', 0, 'report_board'),
                                              ('Price', 941.0, 'report_price'), ('BS', 'S', 'report_side')])
def test_report_that_does_not_match_what_was_sent_freezes(field, value, code):
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.orders[0][field] = value
    run(ex, at(DAY1, 9, 5), mono=at(DAY1, 9, 5).timestamp() + 100)
    assert ledger.get_intent('i' * 20).reason == code


def test_inventory_short_freezes_instead_of_selling():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 10, 940.0)
    close(ex, DAY1)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 5  # Owner sold some by hand.
    run(make(broker), at(DAY2, 9, 0, 5))
    assert [r.side for r in broker.sent] == ['buy'] and ledger.get_intent('i' * 20).reason == 'inventory_short'


def test_missed_close_freezes_next_day():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))  # The job dies before 13:31.
    new_day(broker, DAY2)
    run(make(broker), at(DAY2, 9, 0, 5))
    assert ledger.get_intent('i' * 20).reason == 'missed_close' and len(broker.sent) == 1


def test_cancel_during_session_cancels_open_order_then_closes():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    assert ledger.request_cancel('i' * 20, OWNER) == 'cancel_requested'
    assert ledger.request_cancel('i' * 20, 'U' + 'b' * 32) is None
    run(ex, at(DAY1, 9, 10), mono=at(DAY1, 9, 10).timestamp() + 100)
    cancel = broker.sent[-1]
    assert cancel.action == 'cancel' and cancel.order_no == 'A0001'
    close(ex, DAY1)
    assert ledger.get_intent('i' * 20).state == 'cancelled'
    assert any('已取消' in t for _, t, _ in notices)


def test_armed_cancel_and_expiry():
    arm(session=DAY2.isoformat())
    assert ledger.request_cancel('i' * 20, OWNER) == 'cancelled'
    assert ledger.request_cancel('i' * 20, OWNER) == 'cancelled'
    ledger.create_intent(KEY, 'j' * 20, OWNER, intent(), now=1_765_000_000)
    broker = Broker()
    new_day(broker, DAY2)
    run(make(broker), at(DAY2, 9, 0, 5))
    assert ledger.get_intent('j' * 20).state == 'expired' and broker.sent == []


def test_needs_run():
    assert not lx.needs_run(DAY1)
    arm(session=DAY2.isoformat())
    assert not lx.needs_run(DAY1) and lx.needs_run(DAY2) and lx.needs_run(date.max)


def test_signature_covers_every_field():
    fields = ledger.signed_fields('i' * 20, OWNER, intent(), 1)
    sig = ledger.sign(KEY, fields)
    assert sig != ledger.sign(KEY, {**fields, 'owner': 'U' + 'b' * 32})
    assert sig != ledger.sign(KEY, ledger.signed_fields('i' * 20, OWNER, intent(buy_price='941.00'), 1))
    with pytest.raises(ValueError):
        ledger.sign('short', fields)


def test_order_reply_parsing():
    from types import SimpleNamespace as NS
    good = NS(Success=True, objValue=NS(ResultCount=NS(MsgCode='0001'), ResultList=[
        NS(ReplyCode=0, OrderNO='A1234', ErrNO='', Advisory='x')]))
    assert ys.parse_order_reply(good) == ys.OrderOutcome('accepted', '', 'A1234')
    bad = NS(Success=True, objValue=NS(ResultCount=NS(MsgCode='0001'), ResultList=[
        NS(ReplyCode=1, OrderNO='', ErrNO='13033', Advisory='總委託金額超過限額')]))
    assert ys.parse_order_reply(bad) == ys.OrderOutcome('rejected', 'err_13033')
    assert ys.parse_order_reply(None).state == 'unknown'
    assert ys.parse_order_reply(NS(Success=False, objValue=None)).state == 'unknown'
    two = NS(Success=True, objValue=NS(ResultCount=NS(MsgCode='0001'), ResultList=[good.objValue.ResultList[0]] * 2))
    assert ys.parse_order_reply(two).state == 'unknown'
    assert ys.parse_order_reply(NS(Success=True, objValue=NS(ResultCount=NS(MsgCode='9999'), ResultList=[]))).state \
        == 'unknown'


def test_second_executor_cannot_send_while_the_first_holds_the_lease():
    arm()
    broker = Broker()
    first, second = make(broker), make(broker)
    run(first, at(DAY1, 8, 50))
    with pytest.raises(lx.Halt):
        run(second, at(DAY1, 9, 0, 5))
    assert broker.sent == []
    first.release()
    run(second, at(DAY1, 9, 0, 5))
    assert len(broker.sent) == 2


def test_settling_twice_counts_once_and_tampering_freezes():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 10, 940.0)
    close(ex, DAY1)
    ex.release()
    again = make(broker)  # A restart after the close.
    close(again, DAY1)
    row = ledger.get_intent('i' * 20)
    assert row.bought == 10 and row.state == 'holding'
    from app.db import Session
    with Session.begin() as s:
        s.get(ledger.LiveIntent, row.id).bought = 1000  # A database writer without the key.
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 5000
    ex = make(broker)
    run(ex, at(DAY2, 9, 0, 5))
    assert [r.side for r in broker.sent] == ['buy'] and ex.counters.halted == 1
    assert lx.needs_run(DAY3)  # The next run starts too, so the owner is told.


def test_cancel_between_legs_stops_the_second_leg():
    arm()
    broker = Broker()
    ex = make(broker)
    original = broker.place_stock_order

    def cancel_after_first(request, **kw):
        outcome = original(request, **kw)
        ledger.request_cancel('i' * 20, OWNER)
        return outcome
    broker.place_stock_order = cancel_after_first
    run(ex, at(DAY1, 9, 0, 5))
    assert len(broker.sent) == 1 and ex.counters.halted == 1


def test_two_intents_on_one_symbol_share_the_inventory():
    for name in ('i', 'j'):
        ledger.create_intent(KEY, name * 20, OWNER, intent(legs=[{'board': 'odd', 'shares': 10}], shares=10,
                                                            notional='9400.00'), now=1_765_000_000)
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    for request in broker.sent:
        broker.fill(request, 10, 940.0)
    close(ex, DAY1)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0].update(TradingQty=10, OddTradingQty=10)  # Only one intent's shares are left.
    run(make(broker), at(DAY2, 9, 0, 5))
    assert [r.side for r in broker.sent].count('sell') == 0
    assert {ledger.get_intent(n * 20).reason for n in 'ij'} == {'inventory_short'}


def test_missing_sell_report_at_close_freezes_instead_of_settling():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 10, 940.0)
    close(ex, DAY1)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0].update(TradingQty=10, OddTradingQty=10)
    ex = make(broker)
    run(ex, at(DAY2, 9, 0, 5))
    broker.orders.clear()  # The final report lost the sell.
    close(ex, DAY2)
    assert ledger.get_intent('i' * 20).reason == 'order_unresolved'


@pytest.mark.parametrize('field,value', [('SPrice', 0), ('SPrice', 945.0), ('OkQty', -1)])
def test_bad_trade_values_freeze(field, value):
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 10, 940.0)
    broker.trades[0][field] = value
    run(ex, at(DAY1, 9, 5), mono=at(DAY1, 9, 5).timestamp() + 100)
    assert ledger.get_intent('i' * 20).reason == 'report_trade_values'


def odd_buy_day():
    """One odd-lot buy of 10 shares on DAY1, filled and settled; returns the broker."""
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 10, 940.0)
    close(ex, DAY1)
    ex.release()
    assert ledger.get_intent('i' * 20).state == 'holding'
    return broker


def test_deleted_or_replayed_order_rows_freeze():
    from app.db import Session
    broker = odd_buy_day()
    with Session.begin() as s:  # A database writer deletes the settled buy (would allow another buy).
        s.query(ledger.LiveOrder).delete()
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 5000
    notices = []
    ex = make(broker, notices=notices)
    run(ex, at(DAY2, 9, 0, 5))
    assert [r.side for r in broker.sent] == ['buy'] and ex.counters.halted == 1
    assert any('停止所有自動下單' in t for _, t, _ in notices)


def test_replayed_settled_order_freezes():
    from app.db import Session
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    with Session() as s:  # Snapshot of the order row while it was still open (validly MAC'd then).
        old = {c.name: getattr(s.get(ledger.LiveOrder, broker.sent[0].request_id), c.name)
               for c in ledger.LiveOrder.__table__.columns}
    broker.fill(broker.sent[0], 10, 940.0)
    close(ex, DAY1)
    ex.release()
    with Session.begin() as s:  # Put the old row back: the settled fill disappears.
        row = s.get(ledger.LiveOrder, old['request_id'])
        for name, value in old.items():
            setattr(row, name, value)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 5000
    notices = []
    ex = make(broker, notices=notices)
    run(ex, at(DAY2, 9, 0, 5))
    assert [r.side for r in broker.sent] == ['buy'] and ex.counters.halted == 1
    assert any('停止所有自動下單' in t for _, t, _ in notices)


def test_open_order_settles_only_after_two_agreeing_reports():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 4, 940.0)
    run(ex, at(DAY1, 13, 40))
    assert ledger.get_intent('i' * 20).reconciled_through == ''  # One report after the close is not enough.
    broker.fill(broker.sent[0], 2, 940.0)  # A late fill shows up.
    run(ex, at(DAY1, 13, 49))
    assert ledger.get_intent('i' * 20).reconciled_through == ''  # Changed since the last read: wait again.
    run(ex, at(DAY1, 13, 58, 59))
    assert ledger.get_intent('i' * 20).reconciled_through == ''  # Not 10 minutes unchanged yet.
    broker.orders[0]['OrderStatus'] = 0  # Still in transit: never final by waiting.
    run(ex, at(DAY1, 14, 0))
    assert ledger.get_intent('i' * 20).reconciled_through == ''
    broker.orders[0]['OrderStatus'] = 20
    run(ex, at(DAY1, 14, 1))
    run(ex, at(DAY1, 14, 11))
    row = ledger.get_intent('i' * 20)
    assert row.reconciled_through == DAY1.isoformat() and row.bought == 6


def test_terminal_status_settles_at_once_and_unsettled_freezes_late():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.orders[0]['OrderStatus'] = 30
    run(ex, at(DAY1, 13, 40))
    assert ledger.get_intent('i' * 20).state == 'done'  # Cancelled by the broker, nothing filled.
    arm2 = ledger.create_intent(KEY, 'j' * 20, OWNER, intent(legs=[{'board': 'odd', 'shares': 10}], shares=10,
                                                             notional='9400.00'), now=1_765_000_000)
    assert arm2
    broker2 = Broker()
    ex.release()
    ex2 = make(broker2)
    run(ex2, at(DAY1, 9, 0, 5))
    broker2.orders.clear()  # Never in any report.
    run(ex2, at(DAY1, 13, 40))
    run(ex2, at(DAY1, 13, 55))
    assert ledger.get_intent('j' * 20).state == 'active'
    run(ex2, at(DAY1, 14, 15))
    assert ledger.get_intent('j' * 20).reason == 'order_unresolved'


def test_cancel_while_waiting_inside_the_provider_sends_nothing():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    broker.before_send = lambda request: ledger.request_cancel('i' * 20, OWNER)
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    assert broker.sent == []
    orders = ledger.orders_for('i' * 20)
    assert [(o.state, o.code) for o in orders] == [('rejected', 'halted')]


def test_kill_switch_inside_the_provider_sends_nothing():
    from app.db import put
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    broker.before_send = lambda request: put('trade:kill', True)
    try:
        run(make(broker), at(DAY1, 9, 0, 5))
    finally:
        put('trade:kill', False)
    assert broker.sent == [] and ledger.orders_for('i' * 20)[0].code == 'halted'


def test_report_identity_rules():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    row = broker.orders[0]
    row['OrderNo'] = ''  # Not numbered yet: waits, does not settle and does not freeze early.
    run(ex, at(DAY1, 13, 40))
    run(ex, at(DAY1, 13, 55))
    assert ledger.get_intent('i' * 20).state == 'active'
    row['OrderNo'], row['BasketNo'] = 'A0001', 'someoneelse'  # Our order number; Yuanta rewrote the basket.
    run(ex, at(DAY1, 14, 0))
    assert ledger.get_intent('i' * 20).state == 'active'  # The number from our own send decides.
    assert ex.counters.basket_shapes == {'other11'}


def test_fractional_quantities_are_refused():
    assert lx._int('10') == 10 and lx._int(10.0) == 10 and lx._int(Decimal('1E+3')) == 1000
    assert lx._int(10.5) is None and lx._int('10.5') is None and lx._int(True) is None and lx._int(None) is None


def test_reserve_refuses_when_the_lease_was_lost():
    row = arm()
    assert ledger.reserve_order(row, 'r1', 'buy', 'odd', DAY1.isoformat(), '2330', 10, Decimal('940'),
                                states=('armed',), fence=(lx.LEASE_KEY, 'not-the-holder', 60)) == 'stale'
    assert ledger.orders_for(row.id) == [] and ledger.get_intent(row.id).version == row.version
    assert ledger.reserve_order(row, 'r1', 'buy', 'odd', DAY1.isoformat(), '2330', 10, Decimal('940'),
                                states=('active',)) == 'stale'  # Wrong state.
    assert ledger.reserve_order(row, 'r1', 'buy', 'odd', DAY1.isoformat(), '2330', 10, Decimal('940'),
                                states=('armed',)) == 'ok'
    assert ledger.order_ids(ledger.get_intent(row.id)) == ['r1']
    assert ledger.reserve_order(row, 'r2', 'buy', 'odd', DAY1.isoformat(), '2330', 10, Decimal('940'),
                                states=('armed',)) == 'exists'
    assert ledger.order_ids(ledger.get_intent(row.id)) == ['r1']  # Rolled back with the failed insert.


def test_replayed_or_deleted_intent_rows_halt_everything():
    from app.db import Session
    row = arm()
    with Session() as s:
        old = {c.name: getattr(s.get(ledger.LiveIntent, row.id), c.name) for c in ledger.LiveIntent.__table__.columns}
    assert ledger.request_cancel(row.id, OWNER) == 'cancelled'
    assert ledger.manifest_problem() == ''
    with Session.begin() as s:  # Put the signed 'armed' copy back over the cancelled one.
        current = s.get(ledger.LiveIntent, row.id)
        for name, value in old.items():
            setattr(current, name, value)
    assert ledger.manifest_problem() == 'manifest_intents'
    broker = Broker()
    run(make(broker), at(DAY1, 9, 0, 5))
    assert broker.sent == []
    with Session.begin() as s:
        s.query(ledger.LiveIntent).delete()
    assert ledger.manifest_problem() == 'manifest_intents'
    with Session.begin() as s:
        s.query(ledger.LiveManifest).delete()
    assert ledger.manifest_problem() == ''  # Nothing left at all: nothing to run either.


def test_older_copy_put_back_between_read_and_write_is_not_blessed():
    from app.db import Session
    row = arm()
    reader = ledger.get_intent(row.id)
    with Session() as s:
        old = {c.name: getattr(s.get(ledger.LiveIntent, row.id), c.name) for c in ledger.LiveIntent.__table__.columns}
    assert ledger.move_intent(ledger.get_intent(row.id), reason='x')
    with Session.begin() as s:  # Older signed copy put back; its version matches the stale reader.
        current = s.get(ledger.LiveIntent, row.id)
        for name, value in old.items():
            setattr(current, name, value)
    assert not ledger.move_intent(reader, state='active')  # The manifest entry is the newer MAC.
    assert ledger.manifest_problem() == 'manifest_intents'


@pytest.mark.parametrize('field,value', [('Account', 'S981R7654321'), ('BS', 'S'), ('OrderType', 3), ('OPrice', 941.0),
                                         ('MarketNo', 'TWOTC')])
def test_trade_rows_of_another_order_freeze(field, value):
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 10, 940.0)
    broker.trades[0][field] = value
    run(ex, at(DAY1, 10, 0))
    assert ledger.get_intent('i' * 20).reason == 'report_trade_identity'


def test_order_report_from_another_market_freezes():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.orders[0]['MarketNo'] = 'TWOTCODD'
    run(ex, at(DAY1, 10, 0))
    assert ledger.get_intent('i' * 20).reason == 'report_market'


def test_budget_row_changed_between_check_and_send_sends_nothing():
    from app.db import Session
    arm()
    broker = Broker()

    def corrupt(request):  # Inside the provider, after the first leg: an earlier buy turned 'rejected'.
        if request.board == 'odd':
            with Session.begin() as s:
                first = s.query(ledger.LiveOrder).filter_by(board='regular').one()
                first.state = 'rejected'
    broker.before_send = corrupt
    run(make(broker), at(DAY1, 9, 0, 5))
    assert [r.board for r in broker.sent] == ['regular']  # The second leg was not sent.


def test_hidden_buy_row_during_the_last_check_sends_nothing():
    from app.db import Session
    arm()
    broker = Broker()

    def hide(request):
        if request.board == 'odd':
            with Session.begin() as s:
                s.query(ledger.LiveOrder).filter_by(board='regular').delete()
    broker.before_send = hide
    run(make(broker), at(DAY1, 9, 0, 5))
    assert [r.board for r in broker.sent] == ['regular']


def test_sell_position_changed_during_the_last_check_sends_nothing():
    from app.db import Session
    broker = odd_buy_day()
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0].update(TradingQty=5000, OddTradingQty=10)

    def inflate(request):
        if request.side == 'sell':
            with Session.begin() as s:
                s.query(ledger.LiveOrder).filter_by(side='buy').one().filled = 999
    broker.before_send = inflate
    run(make(broker), at(DAY2, 9, 0, 5))
    assert [r.side for r in broker.sent] == ['buy']


def test_cancel_with_order_number_swapped_inside_the_provider_sends_nothing():
    from app.db import Session
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    assert ledger.request_cancel('i' * 20, OWNER) == 'cancel_requested'

    def swap(request):
        if request.action == 'cancel':
            with Session.begin() as s:
                s.query(ledger.LiveOrder).one().order_no = 'Z9999'
    broker.before_send = swap
    run(ex, at(DAY1, 9, 10), mono=at(DAY1, 9, 10).timestamp() + 100)
    assert [r.action for r in broker.sent] == ['new']


def test_reservation_changed_inside_the_provider_sends_nothing():
    from app.db import Session
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()

    def shrink(request):
        with Session.begin() as s:
            s.query(ledger.LiveOrder).one().shares = 1
    broker.before_send = shrink
    run(make(broker), at(DAY1, 9, 0, 5))
    assert broker.sent == []


def test_settling_done_needs_an_authenticated_read():
    from app.db import Session
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    assert not ex.settling_done(DAY1)
    with Session.begin() as s:  # A row hidden at 13:35 must not end the run early.
        hidden = s.query(ledger.LiveIntent).one()
        saved = {c.name: getattr(hidden, c.name) for c in ledger.LiveIntent.__table__.columns}
        s.delete(hidden)
    assert not ex.settling_done(DAY1)
    with Session.begin() as s:
        s.add(ledger.LiveIntent(**saved))
    close(ex, DAY1)
    assert ex.settling_done(DAY1)


def test_transient_bad_read_while_settling_settles_nothing():
    from app.db import Session
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 4, 940.0)  # Partly filled: final only after 10 stable minutes.
    run(ex, at(DAY1, 13, 40))
    with Session.begin() as s:
        order = s.query(ledger.LiveOrder).one()
        saved = order.filled
        order.filled = 0  # Transient corruption during the settling pass.
    run(ex, at(DAY1, 13, 50))
    assert ledger.get_intent('i' * 20).reconciled_through == ''
    with Session.begin() as s:
        s.query(ledger.LiveOrder).one().filled = saved
    run(ex, at(DAY1, 13, 51))
    run(ex, at(DAY1, 14, 1))
    row = ledger.get_intent('i' * 20)
    assert row.reconciled_through == DAY1.isoformat() and row.bought == 4


def test_malformed_mac_counts_as_changed_and_keeps_the_run_going():
    from app.db import Session
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    with Session.begin() as s:
        s.query(ledger.LiveOrder).one().mac = 'é' * 64  # Not ASCII: compare_digest would raise.
    assert ledger.manifest_problem() == 'row_changed'
    assert not ex.settling_done(DAY1)
    run(ex, at(DAY1, 13, 40))  # No exception; the owner is told.
    assert any('停止所有自動下單' in t for _, t, _ in notices)


def test_transient_reservation_read_cannot_shrink_the_budget(monkeypatch):
    from app.db import Session
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    real = ledger.reserve_order
    saved = {}

    def reserve_then_inflate(row, request_id, *args, **kwargs):
        result = real(row, request_id, *args, **kwargs)
        with Session.begin() as s:  # Changed while the budget is computed ...
            order = s.get(ledger.LiveOrder, request_id)
            saved['price'], order.price = order.price, '99999.00'
        return result

    def restore(request):  # ... and put back before the last check.
        with Session.begin() as s:
            s.get(ledger.LiveOrder, request.request_id).price = saved['price']
    monkeypatch.setattr(ledger, 'reserve_order', reserve_then_inflate)
    broker.before_send = restore
    with pytest.raises(lx.Halt):
        run(make(broker), at(DAY1, 9, 0, 5))
    assert broker.sent == []


def test_yuanta_rewrites_basket_order_is_still_tracked_and_sold_next_day():
    """2026-12-17 PROD: the report carried our order number but another BasketNo."""
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.orders[0]['BasketNo'] = 'Z9'  # What Yuanta returns instead of our id.
    broker.fill(type('R', (), {'request_id': 'Z9'})(), 10, 939.0)
    close(ex, DAY1)
    row = ledger.get_intent('i' * 20)
    assert row.state == 'holding' and row.bought == 10 and ex.counters.frozen == 0
    assert ex.counters.basket_shapes == {'other2'}
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 10
    ex2 = make(broker)
    run(ex2, at(DAY2, 9, 0, 5))
    assert [(r.side, r.shares) for r in broker.sent if r.side == 'sell'] == [('sell', 10)]


def test_report_with_another_order_number_is_not_ours():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.orders[0]['OrderNo'] = 'A0999'  # Same basket, another number: the number we were given wins.
    broker.orders[0]['OkQty'] = 10
    close(ex, DAY1)
    row = ledger.get_intent('i' * 20)
    assert row.bought == 0 and row.reason == 'order_unresolved'


@pytest.mark.parametrize('cut,matches', [(lambda r: r.upper(), True), (lambda r: r[:10], False),
                                         (lambda r: r[:19], False), (lambda r: r + 'x', False),
                                         (lambda r: 'f' * 20, False), (lambda r: '', False)])
def test_unknown_send_matches_rewritten_basket_only_when_clearly_ours(cut, matches):
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)

    def lost(request):
        broker.outcome = None
        broker.orders.append({'TradeDate': {'ushtYear': 2026, 'bytMon': 12, 'bytDay': 15},
                              'BasketNo': cut(request.request_id), 'OrderNo': 'B0001', 'CompanyNo': '2330',
                              'BS': 'B', 'Account': ACCOUNT, 'OrderType': 0, 'MarketNo': 'TWSE', 'APCode': 99,
                              'Price': 940.0, 'OR_QTY': 10, 'OkQty': 0, 'OrderStatus': 30})
        return ys.OrderOutcome('unknown', 'reply_failed')
    broker.outcome = lost
    run(ex, at(DAY1, 9, 0, 5))
    close(ex, DAY1)
    order = ledger.orders_for('i' * 20)[0]
    assert (order.order_no == 'B0001') is matches
    assert (ledger.get_intent('i' * 20).reason == 'order_unresolved') is not matches


def test_basket_shape_labels_hold_no_values():
    rid = 'ab' * 10
    assert lx.basket_shape('', rid) == 'empty' and lx.basket_shape(rid, rid) == 'equal'
    assert lx.basket_shape(rid.upper(), rid) == 'case' and lx.basket_shape(rid[:12], rid) == 'prefix12'
    assert lx.basket_shape('J00K2', rid) == 'other5'


def test_report_row_pointing_at_our_other_order_freezes():
    arm()
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    assert len(broker.orders) == 2
    broker.orders[0]['BasketNo'] = broker.orders[1]['BasketNo']  # Number of leg 1, basket of leg 2.
    run(ex, at(DAY1, 9, 5), mono=at(DAY1, 9, 5).timestamp() + 100)
    assert ledger.get_intent('i' * 20).reason == 'report_claimed_twice'


def test_unknown_send_whose_number_appears_twice_freezes():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)

    def lost(request):
        broker.outcome = None
        base = {'TradeDate': {'ushtYear': 2026, 'bytMon': 12, 'bytDay': 15}, 'OrderNo': 'B0001',
                'CompanyNo': '2330', 'BS': 'B', 'Account': ACCOUNT, 'OrderType': 0, 'MarketNo': 'TWSE',
                'APCode': 99, 'Price': 940.0, 'OR_QTY': 10, 'OkQty': 0, 'OrderStatus': 20}
        broker.orders += [dict(base, BasketNo=request.request_id), dict(base, BasketNo='manual')]
        return ys.OrderOutcome('unknown', 'reply_failed')
    broker.outcome = lost
    run(ex, at(DAY1, 9, 0, 5))
    run(ex, at(DAY1, 9, 5), mono=at(DAY1, 9, 5).timestamp() + 100)
    assert ledger.get_intent('i' * 20).reason == 'duplicate_report'


def test_cancel_works_after_yuanta_rewrote_the_basket():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    broker.orders[0]['BasketNo'] = 'Z9'
    run(ex, at(DAY1, 9, 5), mono=at(DAY1, 9, 5).timestamp() + 100)
    assert ledger.request_cancel('i' * 20, OWNER) == 'cancel_requested'
    run(ex, at(DAY1, 9, 10), mono=at(DAY1, 9, 10).timestamp() + 200)
    cancel = broker.sent[-1]
    assert cancel.action == 'cancel' and cancel.order_no == 'A0001'
    close(ex, DAY1)
    assert ledger.get_intent('i' * 20).state == 'cancelled'


def test_two_of_our_orders_with_one_number_both_freeze():
    arm()
    broker = Broker()
    ex = make(broker)
    original = broker.place_stock_order

    def same_number(request, **kw):
        outcome = original(request, **kw)
        broker.orders[-1]['OrderNo'] = 'A0001'
        return ys.OrderOutcome('accepted', '', 'A0001')
    broker.place_stock_order = same_number
    run(ex, at(DAY1, 9, 0, 5))
    del broker.orders[1]  # The report shows one row for that number.
    run(ex, at(DAY1, 9, 5), mono=at(DAY1, 9, 5).timestamp() + 100)
    assert ledger.get_intent('i' * 20).reason == 'report_claimed_twice'


def odd_unfilled_day(notices=None):
    """One odd-lot buy of 10 shares on DAY1 that does not fill; returns the broker."""
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    close(ex, DAY1)
    ex.release()
    return broker


def test_unfilled_buy_is_placed_again_every_session_until_cancelled():
    notices = []
    broker = odd_unfilled_day(notices)
    row = ledger.get_intent('i' * 20)
    assert row.state == 'active' and row.reconciled_through == DAY1.isoformat()
    assert any('買單今天沒有成交，沒買到的 10 股下個交易日開盤繼續以 940 掛買單' in t for _, t, _ in notices)
    for day in (DAY2, DAY3):
        new_day(broker, day)
        ex = make(broker, notices=notices)
        run(ex, at(day, 9, 0, 5))
        run(ex, at(day, 9, 5), mono=at(day, 9, 5).timestamp() + 100)
        assert (broker.sent[-1].side, broker.sent[-1].shares) == ('buy', 10)
        close(ex, day)
        ex.release()
    assert len(broker.sent) == 3 and ledger.get_intent('i' * 20).state == 'active'
    new_day(broker, DAY3 + timedelta(days=1))
    assert ledger.request_cancel('i' * 20, OWNER) == 'cancel_requested'
    ex = make(broker, notices=notices)
    run(ex, at(DAY3 + timedelta(days=1), 9, 0, 5))
    assert len(broker.sent) == 3 and ledger.get_intent('i' * 20).state == 'cancelled'


def test_buy_price_outside_todays_band_skips_the_day_without_freezing():
    notices = []
    broker = odd_unfilled_day(notices)
    new_day(broker, DAY2)
    broker.band = {'limit_up': 1100.0, 'limit_down': 950.0}  # 940 is below today's limit-down.
    ex = make(broker, notices=notices)
    run(ex, at(DAY2, 9, 0, 5))
    assert len(broker.sent) == 1 and any('不在今日漲跌停' in t for _, t, _ in notices)
    close(ex, DAY2)
    assert ledger.get_intent('i' * 20).state == 'active'


def test_buy_deleted_in_the_yuanta_app_is_not_placed_again():
    notices = []
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    broker.orders[0]['OrderStatus'] = 30  # The owner deleted it in the App.
    close(ex, DAY1)
    row = ledger.get_intent('i' * 20)
    assert row.state == 'done' and row.reason == 'buy_deleted_at_broker'
    assert any('買單在元大被刪除' in t for _, t, _ in notices)


def test_partly_bought_then_deleted_in_the_app_keeps_selling_but_stops_buying():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 4, 940.0)
    broker.orders[0]['OrderStatus'] = 30
    close(ex, DAY1)
    ex.release()
    assert ledger.get_intent('i' * 20).state == 'holding'
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 4
    run(make(broker), at(DAY2, 9, 0, 5))
    assert [(r.side, r.shares) for r in broker.sent[1:]] == [('sell', 4)]


def test_buy_failed_at_the_broker_ends_the_intent():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.orders[0]['OrderStatus'] = 10
    close(ex, DAY1)
    assert ledger.get_intent('i' * 20).reason == 'buy_rejected'


def test_daily_buy_limit_skips_the_day_and_tries_again():
    notices = []
    broker = odd_unfilled_day(notices)
    assert ledger.create_intent(KEY, 'j' * 20, OWNER, intent(legs=[{'board': 'odd', 'shares': 10}], shares=10,
                                                             notional='9400.00', session=DAY2.isoformat()),
                                now=1_765_000_000)
    new_day(broker, DAY2)
    ex = make(broker, notices=notices, env={'SPARK_MAX_NOTIONAL_PER_DAY': '15000'})
    run(ex, at(DAY2, 9, 0, 5))
    run(ex, at(DAY2, 9, 1), mono=at(DAY2, 9, 1).timestamp() + 100)
    assert len(broker.sent) == 2 and any('今天的買進額度已用完' in t for _, t, _ in notices)
    close(ex, DAY2)
    assert {ledger.get_intent(k * 20).state for k in 'ij'} == {'active'}  # Both try again tomorrow.


def test_buy_too_big_for_the_limits_skips_the_day_without_freezing():
    broker = odd_unfilled_day()
    new_day(broker, DAY2)
    notices = []
    run(make(broker, env={'SPARK_MAX_NOTIONAL_PER_DAY': '5000'}, notices=notices), at(DAY2, 9, 0, 5))
    assert len(broker.sent) == 1 and ledger.get_intent('i' * 20).state == 'active'
    assert any(key == f"{'i' * 20}:buylimit:{DAY2.isoformat()}" for _, _, key in notices)


def test_first_session_price_outside_band_retries_tomorrow():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    broker.band = {'limit_up': 1100.0, 'limit_down': 950.0}
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    assert broker.sent == [] and ledger.get_intent('i' * 20).state == 'active'
    close(ex, DAY1)
    ex.release()
    new_day(broker, DAY2)
    broker.band = {'limit_up': 1034.0, 'limit_down': 846.0}
    run(make(broker), at(DAY2, 9, 0, 5))
    assert len(broker.sent) == 1


def test_refused_first_leg_stops_the_second_and_all_later_buys():
    arm()
    broker = Broker()
    broker.outcome = lambda request: ys.OrderOutcome('rejected', 'no_funds')
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    run(ex, at(DAY1, 9, 5), mono=at(DAY1, 9, 5).timestamp() + 100)
    assert len(broker.sent) == 1
    close(ex, DAY1)
    assert ledger.get_intent('i' * 20).reason == 'buy_rejected'


def test_an_order_refused_by_yuanta_still_counts_toward_the_daily_order_limit():
    arm(legs=[{'board': 'odd', 'shares': 1}], shares=1, notional='940.00')
    assert ledger.create_intent(KEY, 'j' * 20, OWNER, intent(legs=[{'board': 'odd', 'shares': 1}], shares=1,
                                                             notional='940.00'), now=1_765_000_001)
    broker = Broker()
    broker.outcome = lambda request: ys.OrderOutcome('rejected', 'no_funds')
    ex = make(broker, env={'SPARK_MAX_ORDERS_PER_DAY': '1'})
    run(ex, at(DAY1, 9, 0, 5))
    run(ex, at(DAY1, 9, 5), mono=at(DAY1, 9, 5).timestamp() + 100)
    assert len(broker.sent) == 1  # The refused send used the only order of the day.


def test_a_send_that_failed_before_the_sdk_call_is_not_counted_and_not_reconciled():
    from app.providers import yuanta_spark_orders as so
    arm(legs=[{'board': 'odd', 'shares': 1}], shares=1, notional='940.00', buy_rule='until_filled')
    broker = Broker()

    def lost(request):
        raise so.OrderNotSent('disconnected')
    broker.before_send = lost
    ex = make(broker, env={'SPARK_MAX_ORDERS_PER_DAY': '1'})
    run(ex, at(DAY1, 9, 0, 5))
    orders = ledger.orders_for('i' * 20)
    assert broker.sent == [] and [(o.state, o.code) for o in orders] == [('rejected', 'pre_disconnected')]
    assert ex.usage(DAY1).orders == 0
    broker.before_send = None
    close(ex, DAY1)  # Nothing to reconcile: not frozen, the buy goes out again next session.
    assert ledger.get_intent('i' * 20).state == 'active'
    ex.release()
    new_day(broker, DAY2)
    run(make(broker, env={'SPARK_MAX_ORDERS_PER_DAY': '1'}), at(DAY2, 9, 0, 5))
    assert len(broker.sent) == 1


def test_a_failing_last_check_inside_the_provider_counts_nothing_and_freezes_nothing():
    from app.providers import yuanta_spark_orders as so
    arm(legs=[{'board': 'odd', 'shares': 1}], shares=1, notional='940.00')
    broker = Broker()
    real = broker.place_stock_order

    def place(request, **kw):  # Like the provider: an error in the caller's last check is "not sent".
        def broken():
            raise RuntimeError('database is locked')
        try:
            broken()
        except Exception:
            raise so.OrderNotSent('guard_failed') from None
        return real(request, **kw)
    broker.place_stock_order = place
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    assert broker.sent == [] and ex.usage(DAY1).orders == 0 and ex.counters.sent == 0
    assert [(o.state, o.code) for o in ledger.orders_for('i' * 20)] == [('rejected', 'pre_guard_failed')]
    close(ex, DAY1)
    assert ledger.get_intent('i' * 20).state == 'active'


def test_a_ledger_error_after_the_reservation_marks_it_not_sent():
    arm(legs=[{'board': 'odd', 'shares': 1}], shares=1, notional='940.00')
    broker = Broker()
    ex = make(broker)
    real = ex.usage_before
    failures = []

    def flaky(order, today, orders=None):
        if not failures:
            failures.append(1)
            raise RuntimeError('database is locked')
        return real(order, today, orders)
    ex.usage_before = flaky
    run(ex, at(DAY1, 9, 0, 5))
    assert broker.sent == [] and ex.usage(DAY1).orders == 0
    assert [(o.state, o.code) for o in ledger.orders_for('i' * 20)] == [('rejected', 'pre_ledger_read')]
    close(ex, DAY1)
    assert ledger.get_intent('i' * 20).state == 'active'


def test_when_even_the_unreserve_fails_the_reservation_stays_and_counts():
    arm(legs=[{'board': 'odd', 'shares': 1}], shares=1, notional='940.00')
    broker = Broker()
    ex = make(broker)
    real_move = ledger.move_order

    def broken(order, today, orders=None):
        raise RuntimeError('database is locked')
    ex.usage_before = broken
    ledger.move_order = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('database is locked'))
    try:
        run(ex, at(DAY1, 9, 0, 5))
    finally:
        ledger.move_order = real_move
    assert broker.sent == []
    assert [o.state for o in ledger.orders_for('i' * 20)] == ['submitting']  # Fail-closed: counted, reconciled.
    del ex.usage_before
    assert ex.usage(DAY1).orders == 1


@pytest.mark.parametrize('state,code,counts', [
    ('accepted', '', True), ('rejected', 'no_funds', True), ('rejected', 'err_13033', True),
    ('rejected', 'halted', False), ('rejected', 'orders_disabled', False), ('rejected', 'pre_band', False),
    ('rejected', '', False)])
def test_reached_broker(state, code, counts):
    class Order:
        pass
    order = Order()
    order.state, order.code = state, code
    assert lx.reached_broker(order) is counts


def test_refusal_after_a_partial_fill_stops_buying_but_keeps_selling():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 4, 940.0)
    close(ex, DAY1)
    ex.release()
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 4
    original = broker.place_stock_order

    def place(request, **kw):
        broker.outcome = (lambda r: ys.OrderOutcome('rejected', 'no_funds')) if request.side == 'buy' else None
        return original(request, **kw)
    broker.place_stock_order = place
    ex = make(broker)
    run(ex, at(DAY2, 9, 0, 5))
    close(ex, DAY2)
    ex.release()
    row = ledger.get_intent('i' * 20)
    assert row.state == 'holding' and row.reason == 'buy_rejected'
    new_day(broker, DAY3)
    broker.store['StkStoreList'][0]['TradingQty'] = 4
    sent = len(broker.sent)
    broker.place_stock_order = original
    run(make(broker), at(DAY3, 9, 0, 5))
    assert [(r.side, r.shares) for r in broker.sent[sent:]] == [('sell', 4)]


def test_sell_never_includes_shares_bought_today():
    arm(legs=[{'board': 'odd', 'shares': 20}], shares=20, notional='18800.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 5, 940.0)
    close(ex, DAY1)
    ex.release()
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 5
    ex = make(broker)
    original = ex.sell
    ex.sell = lambda *a: None  # Hold the sell back until the re-buy has filled.
    run(ex, at(DAY2, 9, 0, 5))
    rebuy = broker.sent[-1]
    assert (rebuy.side, rebuy.shares) == ('buy', 15)
    broker.fill(rebuy, 15, 940.0)
    run(ex, at(DAY2, 9, 5), mono=at(DAY2, 9, 5).timestamp() + 100)
    ex.sell = original
    run(ex, at(DAY2, 9, 6), mono=at(DAY2, 9, 6).timestamp() + 200)
    assert (broker.sent[-1].side, broker.sent[-1].shares) == ('sell', 5)


def test_buy_too_big_for_the_limits_stays_active_even_when_others_used_the_day():
    broker = odd_unfilled_day()
    assert ledger.create_intent(KEY, 'j' * 20, OWNER, intent(legs=[{'board': 'odd', 'shares': 1}], shares=1,
                                                             notional='940.00', session=DAY2.isoformat()),
                                now=1_765_000_000)
    new_day(broker, DAY2)
    ex = make(broker, env={'SPARK_MAX_NOTIONAL_PER_DAY': '5000'})
    run(ex, at(DAY2, 9, 0, 5))
    run(ex, at(DAY2, 9, 1), mono=at(DAY2, 9, 1).timestamp() + 100)
    assert ledger.get_intent('i' * 20).state == 'active'


def test_sold_out_then_partial_rebuy_deleted_in_app_still_sells_the_new_shares():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 4, 940.0)
    close(ex, DAY1)
    ex.release()
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 4
    ex = make(broker)
    run(ex, at(DAY2, 9, 0, 5))
    sell = next(r for r in broker.sent if r.side == 'sell')
    broker.fill(sell, 4, 990.0)
    close(ex, DAY2)
    ex.release()
    row = ledger.get_intent('i' * 20)
    assert row.state == 'holding' and row.sold == 4  # 6 shares still to buy.
    new_day(broker, DAY3)
    ex = make(broker)
    run(ex, at(DAY3, 9, 0, 5))
    rebuy = broker.sent[-1]
    assert (rebuy.side, rebuy.shares) == ('buy', 6)
    broker.fill(rebuy, 2, 940.0)
    broker.orders[-1]['OrderStatus'] = 30  # Deleted in the App after 2 filled.
    run(ex, at(DAY3, 9, 5), mono=at(DAY3, 9, 5).timestamp() + 100)
    run(ex, at(DAY3, 9, 6), mono=at(DAY3, 9, 6).timestamp() + 200)
    assert ledger.get_intent('i' * 20).state == 'holding'  # Not finished in the middle of the day.
    close(ex, DAY3)
    ex.release()
    row = ledger.get_intent('i' * 20)
    assert row.state == 'holding' and row.bought == 6 and row.reason == 'buy_deleted_at_broker'
    new_day(broker, DAY3 + timedelta(days=1))
    broker.store['StkStoreList'][0]['TradingQty'] = 2
    sent = len(broker.sent)
    run(make(broker), at(DAY3 + timedelta(days=1), 9, 0, 5))
    assert [(r.side, r.shares) for r in broker.sent[sent:]] == [('sell', 2)]


# -- buy rule versions -------------------------------------------------------
def arm_rule(created, rule='absent', **kw):
    """An intent signed at `created`; rule 'absent' leaves the field out (orders confirmed before it existed)."""
    payload = intent(**kw)
    if rule == 'absent':
        payload.pop('buy_rule')
    else:
        payload['buy_rule'] = rule
    assert ledger.create_intent(KEY, 'i' * 20, OWNER, payload, now=created)
    return ledger.get_intent('i' * 20)


ODD10 = dict(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')


def test_buy_rule_by_field_and_missing_field_is_session_only():
    early, late = type('R', (), {'created_at': 1_797_000_000})(), type('R', (), {'created_at': 1_797_600_000})()
    assert lx.buy_rule(early, {}) == lx.buy_rule(late, {}) == 'session_day'  # Whenever it was signed.
    assert lx.buy_rule(early, {'buy_rule': 'until_filled'}) == 'until_filled'
    assert lx.buy_rule(late, {'buy_rule': 'session_day'}) == 'session_day'
    assert lx.buy_rule(late, {'buy_rule': 'every_day_forever'}) is None

def test_order_confirmed_before_the_rule_change_is_not_placed_again():
    arm_rule(1_797_000_000, **ODD10)
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    assert [(r.side, r.shares) for r in broker.sent] == [('buy', 10)]  # Its own session: placed as before.
    close(ex, DAY1)
    row = ledger.get_intent('i' * 20)
    assert (row.state, row.reason) == ('done', 'not_filled')
    assert any('只在買進日掛買單，已結束' in t for _, t, _ in notices)
    assert not lx.needs_run(DAY2)
    new_day(broker, DAY2)
    run(make(broker, notices=notices), at(DAY2, 9, 0, 5))
    assert len(broker.sent) == 1  # Nothing the next day.


def test_old_order_out_of_band_on_its_session_ends_at_the_close_with_a_notice():
    arm_rule(1_797_000_000, **ODD10)
    broker, notices = Broker(), []
    broker.band = {'limit_up': 1034.0, 'limit_down': 950.0}  # Buy price 940 below limit-down.
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    close(ex, DAY1)
    row = ledger.get_intent('i' * 20)
    assert broker.sent == [] and (row.state, row.reason) == ('done', 'not_sent')
    assert any('今天沒有送出買單，這筆已結束' in t for _, t, _ in notices)


def test_old_order_partly_bought_only_sells_afterwards():
    arm_rule(1_797_000_000, **ODD10)
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 4, 940.0)
    close(ex, DAY1)
    row = ledger.get_intent('i' * 20)
    assert row.state == 'holding' and row.bought == 4
    assert not any('沒買到的' in t for _, t, _ in notices)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0].update(TradingQty=4, OddTradingQty=4)
    ex = make(broker, notices=notices)
    run(ex, at(DAY2, 9, 0, 5))
    assert [(r.side, r.shares) for r in broker.sent] == [('buy', 10), ('sell', 4)]  # No buy for the other 6.
    broker.fill(broker.sent[-1], 4, 990.0)
    close(ex, DAY2)
    assert ledger.get_intent('i' * 20).state == 'done'


def test_old_order_left_active_by_the_newer_executor_ends_without_sending(monkeypatch):
    arm_rule(1_797_000_000, **ODD10)
    broker, notices = Broker(), []
    with monkeypatch.context() as m:  # Settled on DAY1 by an executor that knew only the new rule.
        m.setattr(lx, 'buy_rule', lambda row, intent: 'until_filled')
        ex = make(broker, notices=notices)
        run(ex, at(DAY1, 9, 0, 5))
        close(ex, DAY1)
    assert ledger.get_intent('i' * 20).state == 'active'
    new_day(broker, DAY2)
    run(make(broker, notices=notices), at(DAY2, 9, 0, 5))
    row = ledger.get_intent('i' * 20)
    assert len(broker.sent) == 1 and (row.state, row.reason) == ('done', 'not_filled')
    assert any('不續掛，已結束' in t for _, t, _ in notices)


def test_order_without_field_signed_after_the_change_is_not_placed_again():
    arm_rule(1_797_600_000, **ODD10)  # Signed after #119 went live, before cards stored the field.
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    close(ex, DAY1)
    assert (ledger.get_intent('i' * 20).state, ledger.get_intent('i' * 20).reason) == ('done', 'not_filled')
    new_day(broker, DAY2)
    run(make(broker), at(DAY2, 9, 0, 5))
    assert [(r.side, r.shares) for r in broker.sent] == [('buy', 10)]

def test_unknown_buy_rule_freezes_and_sends_nothing():
    arm_rule(1_797_600_000, rule='buy_forever', **ODD10)
    broker, notices = Broker(), []
    run(make(broker, notices=notices), at(DAY1, 9, 0, 5))
    row = ledger.get_intent('i' * 20)
    assert broker.sent == [] and (row.state, row.reason) == ('frozen', 'unknown_buy_rule')


@pytest.mark.parametrize('value', [None, '', 1, True, [], {}, 'UNTIL_FILLED', 'until_filled_v2'])
def test_buy_rule_present_but_not_a_known_name_is_unknown(value):
    row = type('R', (), {'created_at': 1_797_600_0000})()
    assert lx.buy_rule(row, {'buy_rule': value}) is None


def test_signed_null_buy_rule_freezes_and_sends_nothing():
    arm_rule(1_797_600_000, rule=None, **ODD10)
    broker = Broker()
    run(make(broker), at(DAY1, 9, 0, 5))
    row = ledger.get_intent('i' * 20)
    assert broker.sent == [] and (row.state, row.reason) == ('frozen', 'unknown_buy_rule')


def test_cancel_goes_out_even_when_this_executor_does_not_know_the_rule(monkeypatch):
    arm(**ODD10)
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    assert ledger.request_cancel('i' * 20, OWNER) == 'cancel_requested'
    monkeypatch.setattr('app.trading.live_calculations.BUY_RULES', frozenset())  # e.g. rolled back to a version without this rule
    run(ex, at(DAY1, 9, 10), mono=at(DAY1, 9, 10).timestamp() + 100)
    assert broker.sent[-1].action == 'cancel'
    close(ex, DAY1)
    assert ledger.get_intent('i' * 20).state == 'cancelled'


def test_cancel_after_the_last_buy_time_still_goes_out_until_1325():
    arm(**ODD10)
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    ledger.request_cancel('i' * 20, OWNER)
    run(ex, at(DAY1, 13, 22), mono=at(DAY1, 13, 22).timestamp() + 100)
    assert broker.sent[-1].action == 'cancel'


def test_cancel_too_late_tells_the_owner_to_delete_it_in_the_app():
    arm(**ODD10)
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    ledger.request_cancel('i' * 20, OWNER)
    run(ex, at(DAY1, 13, 26), mono=at(DAY1, 13, 26).timestamp() + 100)
    run(ex, at(DAY1, 13, 27), mono=at(DAY1, 13, 27).timestamp() + 200)
    assert all(r.action == 'new' for r in broker.sent)
    late = [t for _, t, _ in notices if '撤單截止' in t]
    assert len(late) == 1 and '元大 App' in late[0] and '已送出撤單' not in late[0]


def test_refused_cancel_tells_the_owner_at_once():
    arm(**ODD10)
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    ledger.request_cancel('i' * 20, OWNER)
    broker.outcome = lambda request: ys.OrderOutcome('rejected', 'refused', '')
    run(ex, at(DAY1, 9, 10), mono=at(DAY1, 9, 10).timestamp() + 100)
    assert broker.sent[-1].action == 'cancel'
    assert any('撤單被元大拒絕' in t for _, t, _ in notices)


def test_rebuy_is_skipped_when_our_own_sell_would_trade_with_it():
    arm(sell_gain_pct='2.00', **ODD10)
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 4, 900.0)  # Low fill: 900 * 1.02 = 918, under the 940 buy price.
    close(ex, DAY1)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0].update(TradingQty=4, OddTradingQty=4)
    ex = make(broker, notices=notices)
    run(ex, at(DAY2, 9, 0, 5))
    run(ex, at(DAY2, 9, 1))
    assert [(r.side, r.shares, r.price) for r in broker.sent[1:]] == [('sell', 4, Decimal('918'))]
    assert len([t for _, t, _ in notices if '互相成交' in t]) == 1
    # The sell fills: nothing to trade with any more, so the held-back buy goes out. (A new executor
    # could not compare yesterday's lots any more after this sell: it waits until tomorrow.)
    broker.fill(broker.sent[1], 4, 918.0)
    run(ex, at(DAY2, 9, 30), mono=at(DAY2, 9, 30).timestamp() + 100)
    assert [(r.side, r.shares, r.price) for r in broker.sent[2:]] == [('buy', 6, Decimal('940.00'))]
    assert len([t for _, t, _ in notices if '互相成交' in t]) == 1  # Said once.


def test_sell_is_skipped_when_another_orders_resting_buy_would_trade_with_it():
    arm(sell_gain_pct='2.00', **ODD10)
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 10, 900.0)
    close(ex, DAY1)
    payload = intent(session=DAY2.isoformat(), **ODD10)
    assert ledger.create_intent(KEY, 'j' * 20, OWNER, payload, now=1_765_000_001)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0].update(TradingQty=10, OddTradingQty=10)
    ex = make(broker, notices=notices)
    original = ex.live_rows
    ex.live_rows = lambda: [r for r in original() if r.id == 'j' * 20]  # Sells go first in a pass, so
    run(ex, at(DAY2, 9, 0, 5))                                          # the other buy rests from an earlier one.
    ex.live_rows = original
    run(ex, at(DAY2, 9, 1))
    assert [(r.side, r.price) for r in broker.sent[1:]] == [('buy', Decimal('940.00'))]
    assert any('賣單先不掛' in t for _, t, _ in notices)
    broker.fill(broker.sent[1], 10, 940.0)  # The other order's buy is filled: the sell goes out now.
    run(ex, at(DAY2, 9, 5), mono=at(DAY2, 9, 5).timestamp() + 100)
    assert [(r.side, r.shares, r.price) for r in broker.sent[2:]] == [('sell', 10, Decimal('918'))]


def test_old_order_day_quota_notice_does_not_promise_tomorrow():
    arm_rule(1_797_000_000, **ODD10)
    broker, notices = Broker(), []
    ex = make(broker, notices=notices, env={'SPARK_MAX_NOTIONAL_PER_DAY': '9500'})
    usage = so.DayUsage(orders=0, notional=Decimal('9000'))
    ex.usage = lambda today, orders=None: usage
    run(ex, at(DAY1, 9, 0, 5))
    texts = [t for _, t, _ in notices if '額度已用完' in t]
    assert broker.sent == [] and texts and '收盤後結束' in texts[0] and '下個交易日再掛' not in texts[0]


def test_old_active_order_with_a_missed_close_freezes_instead_of_ending(monkeypatch):
    arm_rule(1_797_000_000, **ODD10)
    broker = Broker()
    with monkeypatch.context() as m:
        m.setattr(lx, 'buy_rule', lambda row, intent: 'until_filled')
        ex = make(broker)
        run(ex, at(DAY1, 9, 0, 5))
        close(ex, DAY1)
    new_day(broker, DAY3)  # DAY2 never closed.
    run(make(broker), at(DAY3, 9, 0, 5))
    row = ledger.get_intent('i' * 20)
    assert (row.state, row.reason) == ('frozen', 'missed_close') and len(broker.sent) == 1


def test_only_the_crossing_board_is_held_back():
    arm(sell_gain_pct='2.00', legs=[{'board': 'regular', 'shares': 1000}, {'board': 'odd', 'shares': 10}],
        shares=1010, notional='949400.00')
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[1], 4, 900.0)  # Only the odd lot fills, low.
    close(ex, DAY1)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0].update(TradingQty=4, OddTradingQty=4)
    ex = make(broker, notices=notices)
    run(ex, at(DAY2, 9, 0, 5))
    assert [(r.side, r.board, r.shares) for r in broker.sent[2:]] == [('sell', 'odd', 4), ('buy', 'regular', 1000)]
    assert any('零股買單先不掛' in t for _, t, _ in notices)


def test_cancel_accepted_but_not_confirmed_by_1325_is_still_warned():
    arm(**ODD10)
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    ledger.request_cancel('i' * 20, OWNER)
    run(ex, at(DAY1, 13, 24), mono=at(DAY1, 13, 24).timestamp() + 100)
    assert broker.sent[-1].action == 'cancel'  # Accepted; the report still shows the order as 20.
    run(ex, at(DAY1, 13, 26), mono=at(DAY1, 13, 26).timestamp() + 200)
    late = [t for _, t, _ in notices if '撤單截止' in t]
    assert len(late) == 1 and '已送出撤單但元大還沒回報撤銷' in late[0]


def test_refused_cancel_then_deadline_warns_twice_to_the_owner_only():
    arm(**ODD10)
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    ledger.request_cancel('i' * 20, OWNER)
    broker.outcome = lambda request: ys.OrderOutcome('rejected', 'refused', '')
    run(ex, at(DAY1, 9, 10), mono=at(DAY1, 9, 10).timestamp() + 100)
    run(ex, at(DAY1, 13, 26), mono=at(DAY1, 13, 26).timestamp() + 200)
    run(ex, at(DAY1, 13, 27), mono=at(DAY1, 13, 27).timestamp() + 300)
    warned = [(o, t) for o, t, _ in notices if '撤單' in t]
    assert len(warned) == 2 and {o for o, _ in warned} == {OWNER}
    assert len([1 for _, t in warned if '撤單截止' in t]) == 1


# -- limits (owner, 2026-12-18) and environment ---------------------------------
FULL_SELL = {'SPARK_MAX_SELL_SHARES_PER_ORDER': '2000', 'SPARK_MAX_SELL_NOTIONAL_PER_ORDER': '3000000',
             'SPARK_MAX_SELL_ORDERS_PER_DAY': '5', 'SPARK_MAX_SELL_NOTIONAL_PER_DAY': '5000000'}


@pytest.mark.parametrize('missing', ['SPARK_MAX_SHARES_PER_ORDER', 'SPARK_MAX_NOTIONAL_PER_ORDER',
                                     'SPARK_MAX_ORDERS_PER_DAY', 'SPARK_MAX_NOTIONAL_PER_DAY'])
def test_no_buy_when_any_buy_limit_is_missing_and_nothing_freezes(missing):
    arm(**ODD10)
    broker, notices = Broker(), []
    ex = make(broker, notices=notices, env={missing: ''})
    run(ex, at(DAY1, 9, 0, 5))
    run(ex, at(DAY1, 9, 1))
    row = ledger.get_intent('i' * 20)
    assert broker.sent == [] and row.state == 'active'
    texts = [t for _, t, _ in notices if '下單額度' in t]
    assert len(texts) == 1 and '今天不送新的買單' in texts[0]


def test_bad_buy_limit_also_stops_buys_only():
    arm(**ODD10)
    broker, notices = Broker(), []
    run(make(broker, notices=notices, env={'SPARK_MAX_ORDERS_PER_DAY': '0'}), at(DAY1, 9, 0, 5))
    assert broker.sent == [] and any('格式錯誤' in t for _, t, _ in notices)
    assert ledger.get_intent('i' * 20).state == 'active'


def test_sells_and_cancels_go_on_without_buy_limits():
    arm(**ODD10)
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 4, 940.0)
    close(ex, DAY1)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0].update(TradingQty=4, OddTradingQty=4)
    ex = make(broker, notices=notices, env={'SPARK_MAX_NOTIONAL_PER_DAY': ''})
    run(ex, at(DAY2, 9, 0, 5))
    assert [(r.side, r.shares) for r in broker.sent[1:]] == [('sell', 4)]  # The re-buy of 6 waits for limits.
    ledger.request_cancel('i' * 20, OWNER)
    run(ex, at(DAY2, 9, 10), mono=at(DAY2, 9, 10).timestamp() + 100)
    assert broker.sent[-1].action == 'cancel'


def test_partly_set_sell_limits_stop_new_sells_only():
    arm(**ODD10)
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 4, 940.0)
    close(ex, DAY1)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0].update(TradingQty=4, OddTradingQty=4)
    ex = make(broker, notices=notices, env={'SPARK_MAX_SELL_SHARES_PER_ORDER': '100'})
    run(ex, at(DAY2, 9, 0, 5))
    assert [(r.side, r.shares) for r in broker.sent[1:]] == [('buy', 6)]
    assert any('只設定了一部分' in t and '賣單' in t for _, t, _ in notices)
    assert ledger.get_intent('i' * 20).state == 'holding'


def test_explicit_sell_day_limit_skips_the_day_before_any_part_is_sent():
    arm(legs=[{'board': 'regular', 'shares': 1000}, {'board': 'odd', 'shares': 10}], shares=1010,
        notional='949400.00')
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 1000, 940.0)
    broker.fill(broker.sent[1], 10, 940.0)
    close(ex, DAY1)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0].update(TradingQty=1010, OddTradingQty=10)
    # 1000 @ 990 fits, the 10-share part would take the day over 990,000.
    ex = make(broker, notices=notices, env={**FULL_SELL, 'SPARK_MAX_SELL_NOTIONAL_PER_DAY': '995000'})
    run(ex, at(DAY2, 9, 0, 5))
    assert [r for r in broker.sent if r.side == 'sell'] == []
    assert any('超過賣出額度' in t for _, t, _ in notices)
    close(ex, DAY2)
    assert ledger.get_intent('i' * 20).state == 'holding'  # Kept; placed again on a later session.


def test_explicit_sell_limits_count_every_order_of_the_day():
    arm(**ODD10)
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 10, 940.0)
    close(ex, DAY1)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0].update(TradingQty=10, OddTradingQty=10)
    ex = make(broker, env={**FULL_SELL, 'SPARK_MAX_SELL_ORDERS_PER_DAY': '1'})
    run(ex, at(DAY2, 9, 0, 5))
    assert [(r.side, r.shares) for r in broker.sent[1:]] == [('sell', 10)]
    assert ex.usage(DAY2, side='sell') == so.DayUsage(orders=1, notional=Decimal('9900.00'))
    assert ex.usage(DAY2, side='buy') == so.DayUsage()  # Sells never use up the buy quota.


@pytest.mark.parametrize('bought,sold,problem', [(10, 0, ''), (10, 10, ''), (0, 0, ''), (11, 0, 'over_bought'),
                                                 (4, 5, 'over_sold'), (-1, 0, 'negative'), (4, -1, 'negative')])
def test_position_problem(bought, sold, problem):
    assert lx.position_problem(intent(**ODD10), bought, sold) == problem


def test_abnormal_position_freezes_instead_of_selling(monkeypatch):
    arm(**ODD10)
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 4, 940.0)
    close(ex, DAY1)
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0].update(TradingQty=40, OddTradingQty=40)
    ex = make(broker, notices=notices)
    real = lx.position
    monkeypatch.setattr(lx, 'position', lambda orders: (lambda b, c, s: (b, c, 7))(*real(orders)))  # sold 7 > bought 4
    monkeypatch.setattr(ex, 'trusted', lambda row: True)
    run(ex, at(DAY2, 9, 0, 5))
    row = ledger.get_intent('i' * 20)
    assert (row.state, row.reason) == ('frozen', 'position_over_sold')
    assert not [r for r in broker.sent if r.side == 'sell']


def test_uat_login_never_touches_the_ledger():
    arm(**ODD10)
    broker = Broker()
    broker.settings.environment = 'UAT'
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    assert broker.sent == [] and ledger.get_intent('i' * 20).state == 'armed' and ex.counters.halted == 1
    from app.db import Session, Lease
    with Session() as s:
        assert s.query(Lease).count() == 0  # Not even the executor lease.


def test_display_copies_and_test_cards_are_never_executed():
    from app.db import put
    # A saved test card, and a forged display copy claiming to be live: neither is a signed ledger row.
    put('trade:intent:' + 'a' * 20, {'id': 'a' * 20, 'owner': OWNER, 'status': 'pending_review',
                                     'intent': {**intent(**ODD10), 'execution': 'save_only'}})
    put('trade:intent:' + 'b' * 20, {'id': 'b' * 20, 'owner': OWNER, 'status': 'armed',
                                     'intent': {**intent(**ODD10), 'execution': 'live_v1'}})
    assert not lx.needs_run(DAY1)
    broker = Broker()
    run(make(broker), at(DAY1, 9, 0, 5))
    assert broker.sent == []


def test_report_matching_moved_unchanged():
    """Split step 2: the matching rules live in live_matching; the executor delegates."""
    import ast
    from pathlib import Path
    from types import SimpleNamespace
    from app.trading import live_executor as lx, live_matching as lm
    assert lx.ODD_APCODES is lm.ODD_APCODES
    tree = ast.parse(Path(lm.__file__).read_text(encoding='utf-8'))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert imported == {'decimal', 'app.trading.live_calculations'}   # No ledger, SDK or I/O.
    order = SimpleNamespace(symbol='2330', side='buy', board='odd', price='50.00', shares=10)
    item = {'CompanyNo': '2330', 'MarketNo': '5', 'Account': 'A1', 'OrderType': '0', 'BS': 'B',
            'APCode': '4', 'Price': '50', 'OR_QTY': '10', 'OkQty': '3'}
    for change, code in [({}, ''), ({'APCode': '0'}, 'board'), ({'OkQty': '11'}, 'overfill'),
                         ({'BS': 'S'}, 'side'), ({'Price': '50.01'}, 'price')]:
        row = {**item, **change}
        assert lx.Executor.mismatch(order, row, 'A1', 'TW') == lm.mismatch(order, row, 'A1', 'TW') == code
    trade = {'CompanyNo': '2330', 'MarketNo': '1', 'Account': 'A1', 'BS': 'B', 'OrderType': '0', 'OPrice': '50'}
    assert lx.Executor.trade_mismatch(order, trade, 'A1', 'TW') is lm.trade_mismatch(order, trade, 'A1', 'TW') is False


def test_reconciliation_moved_unchanged():
    """Split step 3: reconcile/account live in live_reconciliation; Executor inherits them as they were."""
    import ast
    import subprocess
    from pathlib import Path
    from app.trading import live_reconciliation as lr
    assert issubclass(lx.Executor, lr.ReconciliationMixin)
    assert lx.Executor.reconcile is lr.ReconciliationMixin.reconcile
    assert lx.Executor.account is lr.ReconciliationMixin.account
    assert lx.TERMINAL_STATUS is lr.TERMINAL_STATUS and lx.ORDER_NO is lr.ORDER_NO
    assert lx.SETTLE_STABLE is lr.SETTLE_STABLE
    tree = ast.parse(Path(lr.__file__).read_text(encoding='utf-8'))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert imported == {'json', 're', 'datetime', 'decimal', 'app.trading', 'app.trading.live_calculations'}
    assert 'live_executor' not in Path(lr.__file__).read_text(encoding='utf-8').split('"""', 2)[2]  # No cycle.


def test_settlement_moved_unchanged():
    """Split step 4: settlement lives in live_settlement; same bodies, same names, same Halt."""
    import ast
    import subprocess
    import sys
    from pathlib import Path
    from app.trading import live_common, live_settlement as ls
    assert issubclass(lx.Executor, ls.SettlementMixin)
    for name in ('close_day', 'settle', 'unsettled', 'settling_done'):
        assert getattr(lx.Executor, name) is getattr(ls.SettlementMixin, name), name
    assert lx.Halt is live_common.Halt and ls.Halt is lx.Halt
    assert ls.FINAL == lx.FINAL
    for name in ('buy_left', 'buy_stop', 'money', 'position_problem', 'ledger', 'BUY_RULE_SESSION_DAY',
                 'Decimal', 'ROUND_HALF_UP', 'json'):
        assert getattr(ls, name) is getattr(lx, name), name
    # position / buy_rule resolve through live_executor at call time (tests replace them there).
    source = Path(ls.__file__).read_text(encoding='utf-8')
    tree = ast.parse(source)
    top = {n.module for n in tree.body if isinstance(n, ast.ImportFrom)}
    assert 'app.trading.live_executor' not in top
    for order in ('app.trading.live_executor', 'app.trading.live_settlement'):
        other = ({'app.trading.live_executor', 'app.trading.live_settlement'} - {order}).pop()
        code = f'import {order}, {other}; import app.trading.live_executor as lx; assert lx.Executor.settle'
        assert subprocess.run([sys.executable, '-c', code], cwd=Path(lx.__file__).parents[2]).returncode == 0


def test_settlement_sees_the_executor_module_position(monkeypatch):
    from app.trading import live_settlement as ls
    monkeypatch.setattr(lx, 'position', lambda orders: ('patched', orders))
    monkeypatch.setattr(lx, 'buy_rule', lambda row, intent: ('rule', row, intent))
    assert ls.position([1]) == ('patched', [1]) and ls.buy_rule('r', 'i') == ('rule', 'r', 'i')


def test_waiting_order_survives_a_day_without_settlement():
    """Nothing was sent on the missed day, so there is nothing to reconcile: keep waiting."""
    arm(**ODD10)
    broker, notices = Broker(), []
    broker.band = {'limit_up': 1100.0, 'limit_down': 950.0}
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))  # The run dies before the close.
    assert broker.sent == [] and any('不在今日漲跌停' in t for _, t, _ in notices)
    new_day(broker, DAY2)
    broker.band = {'limit_up': 1034.0, 'limit_down': 846.0}
    run(make(broker), at(DAY2, 9, 0, 5))
    assert len(broker.sent) == 1 and ledger.get_intent('i' * 20).state == 'active'


def test_run_that_failed_after_the_last_send_time_settles_in_a_second_run():
    arm(**ODD10)
    broker = Broker()
    run(make(broker), at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 10, 940.0)
    assert lx.needs_settle(DAY1) is True
    new_lease = make(broker)
    from app.db import Lease, Session
    with Session.begin() as s:
        s.query(Lease).delete()
    close(new_lease, DAY1)
    row = ledger.get_intent('i' * 20)
    assert (row.state, row.bought, row.reconciled_through) == ('holding', 10, DAY1.isoformat())
    assert len(broker.sent) == 1 and lx.needs_settle(DAY1) is False


def test_line_cancel_after_a_missed_close_ends_and_does_not_hold_back_later_buys():
    """2026-12-29: the run died at 13:20, the owner cancelled in the evening."""
    arm(**ODD10)
    broker, notices = Broker(), []
    run(make(broker), at(DAY1, 9, 0, 5))
    assert ledger.request_cancel('i' * 20, OWNER) == 'cancel_requested'
    assert ledger.create_intent(KEY, 'n' * 20, OWNER, intent(session=DAY2.isoformat(), **ODD10), now=1_765_000_100)
    new_day(broker, DAY2)
    ex = make(broker, notices=notices)
    run(ex, at(DAY2, 8, 45))
    row = ledger.get_intent('i' * 20)
    assert (row.state, row.reason) == ('frozen', 'cancel_unsettled')
    assert any('已取消' in t and '元大 App' in t for _, t, _ in notices)
    run(ex, at(DAY2, 9, 0, 5), mono=at(DAY2, 9, 0, 5).timestamp() + 100)
    assert ex.entry_risk['status'] == 'allowed' and len(broker.sent) == 2  # Only the new order was sent.
    assert not [o for o in ledger.orders_on(DAY2.isoformat()) if o.intent_id == 'i' * 20]


def test_waiting_order_goes_on_when_its_first_session_was_missed():
    arm(buy_waits=True, **ODD10)
    broker = Broker()
    new_day(broker, DAY2)  # Nothing ran on DAY1.
    run(make(broker), at(DAY2, 9, 0, 5))
    assert len(broker.sent) == 1 and ledger.get_intent('i' * 20).state == 'active'


def test_order_that_reached_yuanta_still_freezes_after_a_missed_close():
    arm(**ODD10)
    broker = Broker()
    broker.outcome = lambda request: ys.OrderOutcome('rejected', 'no_funds')
    run(make(broker), at(DAY1, 9, 0, 5))
    new_day(broker, DAY2)
    run(make(broker), at(DAY2, 9, 0, 5))
    assert ledger.get_intent('i' * 20).reason == 'missed_close' and len(broker.sent) == 1


def test_waiting_day_without_orders_needs_no_settlement_run():
    arm(**ODD10)
    broker = Broker()
    broker.band = {'limit_up': 1100.0, 'limit_down': 950.0}
    run(make(broker), at(DAY1, 9, 0, 5))
    assert ledger.get_intent('i' * 20).state == 'active' and lx.needs_settle(DAY1) is False


def test_order_confirmed_after_an_idle_stretch_is_sent_by_the_same_run():
    """2026-12-30: the only live order ended at 08:41, the next one was confirmed at 09:48. The
    unused lease had run out, and every pass failed with lease_lost until the run gave up."""
    from app.db import Lease, Session
    arm(**ODD10)
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 8, 45))  # Takes the lease.
    assert ex._owner_token
    assert ledger.request_cancel('i' * 20, OWNER) == 'cancelled'
    run(ex, at(DAY1, 8, 46))  # Nothing live: idle.
    with Session.begin() as s:  # More than LEASE_SECONDS later.
        s.query(Lease).delete()
    assert ledger.create_intent(KEY, 'n' * 20, OWNER, intent(**ODD10), now=1_765_000_100)
    run(ex, at(DAY1, 9, 48))
    assert len(broker.sent) == 1 and ledger.get_intent('n' * 20).state == 'active'


def test_failed_idle_release_is_retried_on_the_next_pass(monkeypatch):
    from app import db
    arm(**ODD10)
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 8, 45))
    assert ledger.request_cancel('i' * 20, OWNER) == 'cancelled'
    real, calls = db.release_lease, []

    def flaky(key, owner):
        calls.append(owner)
        real(key, owner)
        if len(calls) == 1:
            raise RuntimeError('connection lost after commit')
    monkeypatch.setattr(db, 'release_lease', flaky)
    with pytest.raises(RuntimeError):
        run(ex, at(DAY1, 8, 46))
    run(ex, at(DAY1, 8, 46, 5))
    assert ex._owner_token is None and len(calls) == 2
    other = make(broker)
    other.hold_lease()  # Free for another executor.
    with pytest.raises(lx.Halt):
        ex.hold_lease()
