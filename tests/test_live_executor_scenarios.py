"""Item 24: the executor across process deaths, broker disconnects and missing reports.

Fake broker and the isolated test ledger only (tests/conftest.py blocks real sockets): nothing is
sent anywhere and the production ledger is never touched. Each scenario checks the two rules that
matter for real money: an order is never sent twice, and anything the executor cannot prove is
stopped (frozen) instead of being guessed."""
import pytest

from app.providers import yuanta_spark as ys
from app.trading import live_ledger as ledger
from tests.test_live_executor import (ACCOUNT, DAY1, DAY2, Broker, arm, at, close, make, new_day,
                                      release_leases, run, signing_key)  # noqa: F401 (fixtures)


class Crash(BaseException):
    """The process dying (OOM, runner cancelled): not an Exception, so no handler can catch it."""


def run_dies(executor, when):
    """A pass whose broker call fails ends the run (spark-live exits; trade-wake starts another)."""
    with pytest.raises(ConnectionError):
        run(executor, when)
    drop_lease()


def drop_lease():
    from app.db import Session, Lease
    with Session.begin() as s:   # The dead run's lease is gone by the time the next run starts.
        s.query(Lease).delete()


def test_process_dies_after_the_broker_accepted_and_the_next_run_does_not_send_again():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    real = broker.place_stock_order

    def accepted_then_die(request, **kw):
        real(request, **kw)        # Yuanta has the order ...
        raise Crash()               # ... and the run dies before writing the answer down.
    broker.place_stock_order = accepted_then_die
    with pytest.raises(Crash):
        run(make(broker), at(DAY1, 9, 0, 5))
    assert len(broker.sent) == 1
    broker.place_stock_order = real
    drop_lease()
    ex = make(broker)               # A fresh run, as trade-wake would start.
    for minute in (5, 30):
        run(ex, at(DAY1, 9, minute))
    assert len(broker.sent) == 1    # Never placed twice.
    broker.fill(broker.sent[0], 10, 940.0)
    close(ex, DAY1)
    row = ledger.get_intent('i' * 20)
    # Found in the report by its basket: bought, exactly as Yuanta says, and sold from tomorrow.
    assert row.state == 'holding' and row.bought == 10


def test_process_dies_before_the_send_and_nothing_reached_the_broker():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    real = broker.place_stock_order

    def die_first(request, **kw):
        raise Crash()
    broker.place_stock_order = die_first
    with pytest.raises(Crash):
        run(make(broker), at(DAY1, 9, 0, 5))
    assert broker.sent == []
    broker.place_stock_order = real
    drop_lease()
    ex = make(broker)
    run(ex, at(DAY1, 9, 5))
    close(ex, DAY1)
    # The run died between writing 'submitting' and calling Yuanta. The next run cannot know
    # that nothing went out, so it never sends a second copy; at the close the unproven order
    # freezes the intent for the owner to check (fail closed), and nothing counts as bought.
    row = ledger.get_intent('i' * 20)
    assert broker.sent == [] and row.state == 'frozen' and row.reason == 'order_unresolved'
    assert not row.bought


def test_broker_disconnect_during_settlement_settles_nothing_until_reports_return():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 10, 940.0)
    real = broker.order_trade_report
    broker.order_trade_report = lambda: (_ for _ in ()).throw(ConnectionError('disconnected'))
    run_dies(ex, at(DAY1, 13, 40))
    run_dies(make(broker), at(DAY1, 13, 50))
    assert ledger.get_intent('i' * 20).reconciled_through == ''
    broker.order_trade_report = real
    ex = make(broker)
    run(ex, at(DAY1, 13, 55))
    run(ex, at(DAY1, 14, 5))
    row = ledger.get_intent('i' * 20)
    assert row.reconciled_through == DAY1.isoformat() and row.bought == 10


def test_reports_unavailable_through_the_close_freeze_and_nothing_is_sent_the_next_day():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00', sell_price='990.00')
    broker = Broker()
    ex = make(broker)
    run(ex, at(DAY1, 9, 0, 5))
    broker.fill(broker.sent[0], 10, 940.0)
    broker.order_trade_report = lambda: (_ for _ in ()).throw(ConnectionError('disconnected'))
    drop_lease()
    for when in (at(DAY1, 13, 40), at(DAY1, 13, 50), at(DAY1, 14, 15)):
        run_dies(make(broker), when)
    del broker.order_trade_report      # Reports work again only the next morning.
    sent = len(broker.sent)
    new_day(broker, DAY2)              # Yesterday's rows are gone from today's report.
    run(make(broker), at(DAY2, 9, 0, 5))
    assert ledger.get_intent('i' * 20).state == 'frozen'   # DAY1 was never settled: stop, not guess.
    assert len(broker.sent) == sent   # No sell from a position the ledger could not settle.


def test_restart_mid_session_does_not_place_the_same_buy_again():
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    broker = Broker()
    run(make(broker), at(DAY1, 9, 0, 5))
    assert len(broker.sent) == 1
    for minute in (10, 40, 70):
        drop_lease()
        run(make(broker), at(DAY1, 9 + minute // 60, minute % 60))
    assert len(broker.sent) == 1


def test_an_intent_confirmed_twice_is_stored_once():
    """A LINE card confirmed twice (double tap, webhook redelivery) carries the same intent id."""
    arm(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')
    from tests.test_live_executor import KEY, OWNER, intent
    assert not ledger.create_intent(KEY, 'i' * 20, OWNER, intent(legs=[{'board': 'odd', 'shares': 10}],
                                    shares=10, notional='9400.00'), now=1_765_000_001)
    broker = Broker()
    run(make(broker), at(DAY1, 9, 0, 5))
    assert len(broker.sent) == 1
