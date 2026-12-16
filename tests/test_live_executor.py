"""Live LINE-card order executor against a fake broker (no SDK, nothing sent anywhere)."""
import json
from datetime import date, datetime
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
            'sell_gain_pct': None, 'max_notional': '3000000.00'}
    base.update(kw)
    return base


class Broker:
    def __init__(self):
        self.settings = type('S', (), {'account': ACCOUNT})()
        self.sent = []
        self.orders = []      # StkOrderList rows
        self.trades = []      # StkTradeList rows
        self.store = {'StkStoreList': [{'StkCode': '2330', 'TradeKind': 0, 'TradingQty': 0, 'OddTradingQty': 999,
                                        'LotSize': 1000}]}
        self.band = {'limit_up': 1034.0, 'limit_down': 846.0}
        self.outcome = None   # override: callable(request) -> OrderOutcome
        self.counter = 0
        self.today = DAY1

    def watchlist(self, symbols):
        return {s: dict(self.band) for s in symbols}, 0

    def order_trade_report(self):
        return {'StkOrderList': list(self.orders), 'StkTradeList': list(self.trades)}

    def store_summary(self):
        return self.store

    def place_stock_order(self, request, *, limits, usage, instrument, trading_day, market='TW', original=None,
                          confirmed=frozenset()):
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
                                'BS': 'B' if request.side == 'buy' else 'S',
                                'APCode': 0 if request.board == 'regular' else 4, 'Price': float(request.price),
                                'OR_QTY': request.shares, 'OkQty': 0, 'OrderStatus': 20})
        return ys.OrderOutcome('accepted', '', number)

    def fill(self, request, shares, price):
        row = next(o for o in self.orders if o['BasketNo'] == request.request_id)
        row['OkQty'] += shares
        self.trades.append({'OrderNo': row['OrderNo'], 'CompanyNo': row['CompanyNo'], 'OkQty': shares,
                            'SPrice': price, 'DateTime': at(self.today, 10, 30).isoformat()})


def make(broker, env=None, notices=None):
    env = {'TRADE_SIGNING_KEY': KEY, 'TRADE_OWNER_LINE_ID': OWNER, 'SPARK_MAX_SHARES_PER_ORDER': '2000',
           'SPARK_MAX_NOTIONAL_PER_ORDER': '3000000', 'SPARK_MAX_NOTIONAL_PER_DAY': '5000000', **(env or {})}
    sink = notices if notices is not None else []
    ex = lx.Executor(broker, env=env, is_session=lambda day: day.weekday() < 5,
                     notify_send=lambda owner, text, key: sink.append((owner, text, key)))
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
    executor.step(when, mono if mono is not None else when.timestamp())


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
    run(ex, at(DAY1, 13, 31))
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
    run(ex2, at(DAY2, 9, 5))
    assert len([r for r in broker.sent if r.side == 'sell']) == 2
    broker.fill(sells[0], 2000, 990.0)
    broker.fill(sells[1], 100, 991.0)
    run(ex2, at(DAY2, 13, 31))
    row = ledger.get_intent('i' * 20)
    assert row.state == 'done' and row.sold == 2100
    texts = [t for _, t, _ in notices]
    assert any('已全部賣出 2100 股' in t for t in texts) and any('委託書號' in t for t in texts)
    assert len({k for _, _, k in notices}) == len(notices)  # Each notice once.


def test_partial_sell_is_replaced_next_day_with_gain_target():
    arm(sell_gain_pct='3.00', legs=[{'board': 'regular', 'shares': 1000}], shares=1000, notional='940000.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 1000, 930.0)
    run(ex, at(DAY1, 13, 31))
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 1000
    ex = make(broker)
    run(ex, at(DAY2, 9, 0, 5))
    sell = broker.sent[-1]
    # 930 * 1.03 = 957.9 -> next tick (1.0 above 500) = 958, below the 990 sell price.
    assert sell.side == 'sell' and sell.price == Decimal('958') and sell.shares == 1000
    run(ex, at(DAY2, 13, 31))
    assert ledger.get_intent('i' * 20).state == 'holding'
    new_day(broker, DAY3)
    ex = make(broker)
    run(ex, at(DAY3, 9, 0, 5))
    assert broker.sent[-1].side == 'sell' and broker.sent[-1].trade_date is None and len(broker.sent) == 3


def test_target_above_limit_up_skips_the_day():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00', sell_price='1100.00')
    broker, notices = Broker(), []
    ex = make(broker, notices=notices)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 10, 940.0)
    run(ex, at(DAY1, 13, 31))
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 10
    ex = make(broker, notices=notices)
    run(ex, at(DAY2, 9, 0, 5))
    assert [r.side for r in broker.sent] == ['buy']
    assert any('高於今日漲停' in t for _, t, _ in notices)
    run(ex, at(DAY2, 13, 31))
    assert ledger.get_intent('i' * 20).state == 'holding'  # Tries again tomorrow.


def test_preflight_failure_sends_no_leg():
    arm()
    broker = Broker()
    ex = make(broker, env={'SPARK_MAX_SHARES_PER_ORDER': '1000'})  # Regular leg 2000 > cap.
    run(ex, at(DAY1, 9, 0, 5))
    assert broker.sent == [] and ledger.get_intent('i' * 20).state == 'frozen'


def test_bad_signature_and_wrong_owner_freeze():
    row = arm()
    from app.db import Session
    with Session.begin() as s:
        s.get(ledger.LiveIntent, row.id).payload = ledger.canonical(intent(shares=99999))
    broker = Broker()
    run(make(broker), at(DAY1, 9, 0, 5))
    assert broker.sent == [] and ledger.get_intent(row.id).reason == 'bad_signature'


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
    run(ex, at(DAY1, 13, 31))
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
                              'APCode': 99, 'Price': 940.0, 'OR_QTY': 10, 'OkQty': 10, 'OrderStatus': 20})
        broker.trades.append({'OrderNo': 'B0001', 'CompanyNo': '2330', 'OkQty': 10, 'SPrice': 939.5,
                              'DateTime': at(DAY1, 9, 0, 1).isoformat()})
        return ys.OrderOutcome('unknown', 'reply_failed')
    broker.outcome = lost
    run(ex, at(DAY1, 9, 0, 5))
    run(ex, at(DAY1, 13, 31))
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
    run(ex, at(DAY1, 13, 31))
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
    run(ex, at(DAY1, 13, 31))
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
    run(ex, at(DAY1, 13, 31))
    ex.release()
    again = make(broker)  # A restart after the close.
    run(again, at(DAY1, 13, 33))
    row = ledger.get_intent('i' * 20)
    assert row.bought == 10 and row.state == 'holding'
    from app.db import Session
    with Session.begin() as s:
        s.get(ledger.LiveIntent, row.id).bought = 1000  # A database writer without the key.
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0]['TradingQty'] = 5000
    run(make(broker), at(DAY2, 9, 0, 5))
    assert [r.side for r in broker.sent] == ['buy'] and ledger.get_intent(row.id).reason == 'ledger_changed'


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
    run(ex, at(DAY1, 13, 31))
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
    run(ex, at(DAY1, 13, 31))
    new_day(broker, DAY2)
    broker.store['StkStoreList'][0].update(TradingQty=10, OddTradingQty=10)
    ex = make(broker)
    run(ex, at(DAY2, 9, 0, 5))
    broker.orders.clear()  # The final report lost the sell.
    run(ex, at(DAY2, 13, 31))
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
