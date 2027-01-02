"""A fill reported only after the day was settled must not be bought a second time (fake broker)."""
import copy

import pytest

from app.channels import commands
from app.trading import live_executor as lx
from app.trading import live_exposure as ex
from app.trading import live_ledger as ledger
from app.trading import live_rebuy_check as check
from tests import order_drill as drill
from tests import test_live_executor as base
from tests.test_live_executor import DAY1, DAY2, DAY3, OWNER, Broker, arm, at, close, make, new_day, run
from tests.test_live_executor_scenarios import Crash, drop_lease

release_leases, signing_key = base.release_leases, base.signing_key


def first_day(seen=0, late=0, notices=None):
    """100 shares asked; `seen` filled and reported, `late` filled but on no report before the close."""
    arm(legs=[{'board': 'odd', 'shares': 100}], shares=100, notional='94000.00')
    broker = Broker()
    executor = make(broker, notices=notices)
    run(executor, at(DAY1, 9, 0, 5))
    if seen:
        broker.fill(broker.sent[0], seen, 940.0)
    report = copy.deepcopy(broker.order_trade_report())
    if late:
        broker.fill(broker.sent[0], late, 940.0)
    broker.order_trade_report = lambda: report
    close(executor, DAY1)
    del broker.order_trade_report
    new_day(broker, DAY2)
    return broker


def buys(broker):
    return [r.shares for r in broker.sent if r.side == 'buy']


def test_a_late_fill_is_not_bought_again_and_the_owner_is_told(monkeypatch):
    notices = []
    broker = first_day(late=100, notices=notices)
    executor = make(broker, notices=notices)
    run(executor, at(DAY2, 9, 0, 5))
    assert buys(broker) == [100] and executor.counters.rebuy_checks == {'bought_more'}
    assert [t for _, t, k in notices if k.endswith(':rebuy_held') and '不再續掛' in t]
    monkeypatch.setenv('TRADE_OWNER_LINE_ID', OWNER)
    monkeypatch.setattr('app.api.trade.ready', lambda: True)
    assert ex.total(*ledger.snapshot()[1:]) == 94000    # The hidden shares use the holding cap.
    assert '已停止續掛買單' in commands.order_command(OWNER, '查單', '')
    close(executor, DAY2)
    new_day(broker, DAY3)
    broker.lots = []                       # Sold in the App since: the stop still holds.
    run(make(broker), at(DAY3, 9, 0, 5))
    assert buys(broker) == [100] and ledger.get_intent('i' * 20).state == 'active'
    assert ledger.move_intent(ledger.get_intent('i' * 20), state='cancelled', reason='owner_cancel')
    assert ex.total(*ledger.snapshot()[1:]) == 94000    # A cancel does not hide them: only 「釋放」 does.


@pytest.mark.parametrize('seen', [0, 40])
def test_a_normal_unfilled_or_partly_filled_buy_goes_on(seen):
    broker = first_day(seen=seen)
    broker.store['StkStoreList'][0].update(TradingQty=seen, StockQty=seen)
    run(make(broker), at(DAY2, 9, 0, 5))
    assert buys(broker) == [100, 100 - seen]
    drop_lease()
    run(make(broker), at(DAY2, 9, 5))
    assert len(buys(broker)) == 2


@pytest.mark.parametrize('detail, stock, code', [
    ([], 0, ''), (None, 0, ''), ([(DAY1, 40)], 40, 'bought_more'), ([], 40, 'incomplete'),
    ([('x', 40)], 40, 'unreadable'), ([(DAY1, 'x')], 40, 'unreadable'), ('no list', 0, 'unreadable'),
    ([], None, 'unreadable'), ([], 'x', 'unreadable')])
def test_what_the_brokers_lots_say(detail, stock, code):
    rows = detail and detail != 'no list' and [
        {'StkCode': '2330', 'TradeKind': 0, 'StockQty': q,
         'TradeDate': d if isinstance(d, str) else f'{d:%Y/%m/%d}'} for d, q in detail]
    lots = {} if detail == 'no list' else {'UnGainLossDetailList': rows}
    summary = {'StkStoreList': [] if stock is None else [{'StkCode': '2330', 'TradeKind': 0, 'StockQty': stock}]}
    assert check.problem(lots, summary, '2330', DAY1.isoformat(), []) == code


def order(day, side, filled):
    return ledger.LiveOrder(state='closed', side=side, symbol='2330', trade_date=day.isoformat(), filled=filled)


@pytest.mark.parametrize('held, sold, code', [(40, 0, ''), (0, 0, 'not_updated'), (0, 40, 'sold_since'), (40, 1, 'sold_since'),
                                              (50, 40, 'bought_more')])
def test_nothing_is_proved_once_a_sell_went_out(held, sold, code):
    lots = {'UnGainLossDetailList': [{'StkCode': '2330', 'TradeKind': 0, 'StockQty': held,
                                      'TradeDate': f'{DAY1:%Y/%m/%d}'}]}
    summary = {'StkStoreList': [{'StkCode': '2330', 'TradeKind': 0, 'StockQty': held}]}
    orders = [order(DAY1, 'buy', 40)] + ([order(DAY2, 'sell', sold)] if sold else [])
    assert check.problem(lots, summary, '2330', DAY1.isoformat(), orders) == code


def test_a_failing_query_ends_one_run_then_only_holds_the_buy():
    broker, notices = first_day(), []
    broker.unrealized_detail = lambda symbol: (_ for _ in ()).throw(ConnectionError())
    for minute in (1,):
        drop_lease()
        with pytest.raises(ConnectionError):
            run(make(broker), at(DAY2, 9, minute))
    drop_lease()
    for minute in (3, 4):
        run(executor := make(broker, notices=notices), at(DAY2, 9, minute))
        drop_lease()
    assert buys(broker) == [100] and executor.counters.rebuy_checks == {'unreadable'}
    assert len([1 for _, t, k in notices if ':rebuy:' in k]) == 1
    del broker.unrealized_detail
    new_day(broker, DAY3)
    run(make(broker), at(DAY3, 9, 0, 5))   # Readable again: it goes on by itself.
    assert buys(broker) == [100, 100]


def test_the_check_comes_before_a_sell_that_fills_at_once():
    broker = first_day(seen=40, late=40)
    broker.store['StkStoreList'][0].update(TradingQty=80, OddTradingQty=80, StockQty=80)
    real = broker.place_stock_order

    def fills_at_once(request, **kw):
        answer = real(request, **kw)
        if request.side == 'sell':
            broker.fill(request, request.shares, 990.0)
            broker.lots = [{**broker.lots[0], 'StockQty': 40}]
            broker.store['StkStoreList'][0].update(StockQty=40)
        return answer
    broker.place_stock_order = fills_at_once
    run(make(broker), at(DAY2, 9, 0, 5))
    assert buys(broker) == [100] and [r.side for r in broker.sent] == ['buy', 'sell']


@pytest.mark.parametrize('late, cancel, orders', [(50, False, 2), (50, True, 2), (0, False, 4)])
def test_a_crash_between_the_two_legs_leaves_no_leg_unmarked(monkeypatch, late, cancel, orders):
    arm(legs=[{'board': 'regular', 'shares': 1000}, {'board': 'odd', 'shares': 50}], shares=1050,
        notional='987000.00')
    broker = Broker()
    run(executor := make(broker), at(DAY1, 9, 0, 5))
    report = copy.deepcopy(broker.order_trade_report())
    if late:
        broker.fill(broker.sent[1], late, 940.0)
    broker.order_trade_report = lambda: report
    close(executor, DAY1)
    del broker.order_trade_report
    new_day(broker, DAY2)
    real, marks = ledger.move_order, []

    def dies_after_one(order, notice=None, **values):
        if 'code' in values and set(values) == {'code'}:
            marks.append(1)
            if len(marks) == 2:
                raise Crash()
        return real(order, notice=notice, **values)
    monkeypatch.setattr(ledger, 'move_order', dies_after_one)
    with pytest.raises(Crash):
        run(make(broker), at(DAY2, 9, 0, 5))
    drop_lease()
    if late:             # One mark is enough for both legs, also when a cancel comes first.
        assert ex.total(*ledger.snapshot()[1:]) == 987000
    if cancel:
        assert ledger.move_intent(ledger.live_intents()[0], state='cancel_requested')
    run(make(broker), at(DAY2, 9, 1))
    assert len(broker.sent) == orders
    if late:
        assert ex.total(*ledger.snapshot()[1:]) == 987000


def test_the_last_check_refuses_more_than_confirmed(monkeypatch):
    broker = first_day(seen=40)
    broker.store['StkStoreList'][0].update(TradingQty=40, StockQty=40)
    monkeypatch.setattr(lx, 'buy_left', lambda intent, orders, rule, today=None: {'odd': 100})
    run(make(broker), at(DAY2, 9, 0, 5))
    assert buys(broker) == [100]


@pytest.mark.parametrize('start', [0, 6])
def test_random_failures_with_late_reports_never_buy_twice(start):
    late = 0
    for seed in range(start, start + 6):
        orders = drill.Episode(seed, late=.3).run().broker.orders
        late += sum(o['late'] and bool(o['fills']) for o in orders)
    assert late


def test_the_drill_finds_the_double_buy_without_the_check(monkeypatch):
    monkeypatch.setattr(lx.Executor, 'rebuy_problem', lambda self, *a: '')
    with pytest.raises(drill.Violation, match='more than confirmed'):
        for seed in range(12):
            drill.Episode(seed, late=.3).run()
