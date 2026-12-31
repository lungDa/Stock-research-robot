"""Failure drill in CI: a bounded number of the episodes in tests/order_drill.py, plus one plain test
for each defect the drill (or its review) found on 2026-12-31. Simulated broker, test ledger only."""
from decimal import Decimal

import pytest

from app.trading import live_executor as lx
from app.trading import live_ledger as ledger
from tests import order_drill as drill
from tests import test_live_executor as base
from tests.test_live_executor import DAY1, DAY2, Broker, arm, at, close, make, new_day, run
from tests.test_live_executor_scenarios import Crash, drop_lease

signing_key, release_leases = base.signing_key, base.release_leases
ODD = dict(legs=[{'board': 'odd', 'shares': 10}], shares=10, notional='9400.00')


@pytest.mark.parametrize('seed', range(4))
def test_calm_sessions_freeze_nothing_and_match_the_broker(seed):
    drill.Episode(seed, calm=True).run()


@pytest.mark.parametrize('start', range(0, 24, 6))
def test_random_failures_break_no_money_rule(start):
    fired = 0
    for seed in range(start, start + 6):
        fired += len(drill.Episode(seed).run().faults.fired)
    assert fired   # The faults really happened.


@pytest.mark.parametrize('broken, rule', [
    ('resend', 'twice|holding cap'), ('cap', 'holding cap'), ('silent', 'told|without telling')])
def test_the_drill_catches_a_broken_executor(monkeypatch, broken, rule):
    """A drill that cannot fail proves nothing: break one protection at a time and it must notice."""
    if broken == 'cap':
        monkeypatch.setattr(lx.Executor, 'at_risk', lambda self, intents, orders: Decimal(0))
    elif broken == 'silent':
        monkeypatch.setattr(ledger, '_queue', lambda *a: None)
    else:
        def resend(self, request, _real=drill.DrillBroker.place_stock_order, **kw):
            answer = _real(self, request, **kw)
            return _real(self, request, **kw) if request.action == 'new' else answer
        monkeypatch.setattr(drill.DrillBroker, 'place_stock_order', resend)
    with pytest.raises(drill.Violation, match=rule):
        for seed in range(12):
            drill.Episode(seed).run()


def outbox():
    from app.db import Session
    with Session() as s:
        return {n.event_id: n.text for n in s.query(ledger.LiveOutbox)}


def test_dying_right_after_a_freeze_still_tells_the_owner(monkeypatch):
    arm(**ODD)
    broker = Broker()
    executor = make(broker)
    run(executor, at(DAY1, 9, 0, 5))
    broker.orders[0]['OR_QTY'] = 1                       # The report contradicts what was sent.

    def dies(*args, **kw):
        raise Crash()
    monkeypatch.setattr(ledger, 'notify', dies)           # Dead before any later transaction.
    try:
        run(executor, at(DAY1, 9, 5))
    except Crash:
        pass
    assert ledger.get_intent('i' * 20).state == 'frozen' and 'i' * 20 + ':frozen' in outbox()


def rewritten(broker):
    """Yuanta replaces our id in its reports: only the order number can match an order."""
    real = broker.order_trade_report

    def report():
        r = real()
        return {**r, 'StkOrderList': [{**o, 'BasketNo': 'Y' * 25} for o in r['StkOrderList']]}
    broker.order_trade_report = report


def answer_write_fails(monkeypatch, times):
    real, left = ledger.move_order, [times]

    def move(order, notice=None, **values):
        if values.get('state') == 'accepted' and left[0]:
            left[0] -= 1
            raise ConnectionError()
        return real(order, notice=notice, **values)
    monkeypatch.setattr(ledger, 'move_order', move)


@pytest.mark.parametrize('failures', [1, 4])
def test_an_order_number_survives_a_database_outage_and_can_still_be_cancelled(monkeypatch, failures):
    arm(**ODD)
    broker, notices = Broker(), []
    rewritten(broker)
    answer_write_fails(monkeypatch, failures)
    executor = make(broker, notices=notices)
    executor.retry_wait = lambda seconds: None
    run(executor, at(DAY1, 9, 0, 5))
    told = [t for _, t, k in notices if k.endswith(':unstored')]
    assert bool(told) == (failures > 3) and all('A0001' in t for t in told)   # Said at once, with the number.
    if failures > 3:                                     # Still down: nothing else is done on the old state.
        with pytest.raises(lx.Halt):
            run(executor, at(DAY1, 9, 1))
    run(executor, at(DAY1, 9, 2))
    order, = ledger.orders_for('i' * 20)
    assert (order.state, order.order_no) == ('accepted', 'A0001') and len(broker.sent) == 1
    ledger.request_cancel('i' * 20, base.OWNER)
    run(executor, at(DAY1, 9, 5))
    assert broker.sent[-1].action == 'cancel' and broker.sent[-1].order_no == 'A0001'


def test_a_restart_after_dying_mid_send_tells_the_owner_at_once():
    arm(**ODD)
    broker, notices = Broker(), []
    rewritten(broker)
    real = broker.place_stock_order

    def accepted_then_die(request, **kw):
        real(request, **kw)
        raise Crash()
    broker.place_stock_order = accepted_then_die
    with pytest.raises(Crash):
        run(make(broker), at(DAY1, 9, 0, 5))
    broker.place_stock_order = real
    drop_lease()
    executor = make(broker, notices=notices)
    for minute in (1, 2, 3):
        run(executor, at(DAY1, 9, minute))
    assert len(broker.sent) == 1 and len([1 for _, t, k in notices if k.endswith(':orphan') and '不會重送' in t]) == 1


def test_a_restart_that_finds_the_order_in_the_report_tells_its_number():
    arm(**ODD)
    broker, notices = Broker(), []
    real = broker.place_stock_order

    def accepted_then_die(request, **kw):
        real(request, **kw)
        raise Crash()
    broker.place_stock_order = accepted_then_die
    with pytest.raises(Crash):
        run(make(broker), at(DAY1, 9, 0, 5))
    broker.place_stock_order = real
    drop_lease()
    run(make(broker, notices=notices), at(DAY1, 9, 1))
    assert ledger.orders_for('i' * 20)[0].state == 'accepted'
    assert [t for _, t, k in notices if k.endswith(':accepted') and 'A0001' in t]


def test_a_cancel_does_not_wait_for_a_report_that_keeps_failing():
    arm(**ODD)
    broker = Broker()
    run(make(broker), at(DAY1, 9, 0, 5))
    ledger.request_cancel('i' * 20, base.OWNER)
    broker.order_trade_report = lambda: (_ for _ in ()).throw(ConnectionError('report'))
    for minute in (5, 6):                                 # Every new run fails at its first report.
        drop_lease()
        with pytest.raises(ConnectionError, match='report'):
            run(make(broker), at(DAY1, 9, minute))
    assert [r.action for r in broker.sent] == ['new', 'cancel']


def test_a_cancel_cut_off_by_a_crash_is_told_when_reports_keep_failing():
    arm(**ODD)
    broker, notices = Broker(), []
    executor = make(broker)
    run(executor, at(DAY1, 9, 0, 5))
    ledger.request_cancel('i' * 20, base.OWNER)
    broker.before_send = lambda request: (_ for _ in ()).throw(Crash())
    with pytest.raises(Crash):
        run(executor, at(DAY1, 9, 5))
    broker.before_send = None
    broker.order_trade_report = lambda: (_ for _ in ()).throw(ConnectionError('report'))
    drop_lease()
    with pytest.raises(ConnectionError):
        run(make(broker, notices=notices), at(DAY1, 9, 6))
    assert [k for _, _, k in notices if k.endswith(':cancel_retry')]


def test_dying_right_after_a_refused_cancel_still_tells_the_owner(monkeypatch):
    from app.providers import yuanta_spark as ys
    arm(**ODD)
    broker = Broker()
    executor = make(broker)
    run(executor, at(DAY1, 9, 0, 5))
    ledger.request_cancel('i' * 20, base.OWNER)
    broker.outcome = lambda request: ys.OrderOutcome('rejected', 'err_1')

    def dies(*args, **kw):
        raise Crash()
    monkeypatch.setattr(ledger, 'notify', dies)
    monkeypatch.setattr(executor, 'flush_notices', lambda: None)
    run(executor, at(DAY1, 9, 5))
    order, = ledger.orders_for('i' * 20)
    assert order.cancel_state == 'rejected' and f'{order.request_id}:cancel_rejected' in outbox()


def test_a_row_moved_by_another_executor_is_read_again_not_frozen():
    arm(**ODD)
    broker = Broker()
    executor = make(broker)
    stale = ledger.get_intent('i' * 20)
    run(executor, at(DAY1, 9, 0, 5))                      # Moves the intent and adds an order to it.
    assert not executor.trusted(stale)
    assert ledger.get_intent('i' * 20).state == 'active'
    close(executor, DAY1)
    new_day(broker, DAY2)
    run(make(broker), at(DAY2, 9, 0, 5))
    assert len(broker.sent) == 2
