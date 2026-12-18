import json
from decimal import Decimal
from types import SimpleNamespace as Row

import pytest

from app.trading.live_performance import build_live_performance, estimated_fees, read_live_performance

OWNER = 'Uowner'


def intent(id, symbol='2330', shares=1000, state='done', owner=OWNER, kind='STOCK'):
    return Row(id=id, owner=owner, state=state,
               payload=json.dumps({'symbol': symbol, 'kind': kind, 'shares': shares, 'buy_price': '100.00'}))


def order(intent_id, side, day, shares, price, filled, value, state='closed', board='regular'):
    return Row(request_id=f'{intent_id}{side}{day}{board}', intent_id=intent_id, side=side, board=board,
               trade_date=day, symbol='', shares=shares, price=str(price), state=state,
               filled=filled, filled_value=str(value), code='', report_status=50)


def test_round_trip_profit_with_estimated_fees():
    rows = [order('a1', 'buy', '2026-12-01', 1000, 100, 1000, 99500),
            order('a1', 'sell', '2026-12-02', 1000, 105, 1000, 105000)]
    report = build_live_performance([intent('a1')], rows, owner=OWNER)
    buy_fee, _ = estimated_fees(Decimal(99500), 'buy', 'STOCK')
    sell_fee, tax = estimated_fees(Decimal(105000), 'sell', 'STOCK')
    expected = Decimal(105000) - sell_fee - tax - Decimal(99500) - buy_fee
    assert report['closed_trades']['trades'] == 1
    assert Decimal(report['closed_trades']['net_twd']) == expected
    assert report['open_positions'] == {}
    buy = report['execution']['buy']
    assert buy['value_weighted_improvement_bps'] == pytest.approx(50.0)
    assert buy['aggregate_fill_ratio'] == 1.0


def test_partial_sell_is_realized_but_not_a_closed_trade():
    rows = [order('b1', 'buy', '2026-12-01', 1000, 50, 1000, 50000),
            order('b1', 'sell', '2026-12-02', 1000, 55, 400, 22000)]
    report = build_live_performance([intent('b1', state='holding')], rows, owner=OWNER)
    assert report['closed_trades']['trades'] == 0
    assert report['realized_by_session']['trades'] == 1
    assert report['open_positions']['2330']['shares'] == 600
    assert report['execution']['sell']['aggregate_fill_ratio'] == pytest.approx(0.4)


def test_not_filled_and_other_owner_are_not_trades():
    rows = [order('c1', 'buy', '2026-12-01', 1000, 50, 0, 0), order('d1', 'buy', '2026-12-01', 1000, 50, 1000, 50000)]
    report = build_live_performance([intent('c1'), intent('d1', owner='Uother')], rows, owner=OWNER)
    assert report['closed_trades']['trades'] == 0 and report['realized_by_session']['trades'] == 0
    assert report['execution']['buy']['filled_orders'] == 0
    assert report['execution']['buy']['aggregate_fill_ratio'] == 0.0


def test_pending_orders_and_frozen_intents_are_flagged():
    rows = [order('e1', 'buy', '2026-12-01', 1000, 50, 1000, 50000),
            order('e1', 'sell', '2026-12-02', 1000, 55, 0, 0, state='unknown')]
    report = build_live_performance([intent('e1', state='holding'), intent('f1', state='frozen')], rows, owner=OWNER)
    assert report['unsettled_intents'] == ['e1', 'f1']
    assert report['open_positions']['2330']['shares'] == 1000


def test_anomalies_exclude_the_intent():
    bad = [order('g1', 'buy', '2026-12-01', 100, 50, 200, 10000)]
    beyond = [order('h1', 'buy', '2026-12-01', 100, 50, 100, 5100)]
    oversold = [order('i1', 'sell', '2026-12-01', 100, 50, 100, 5000)]
    report = build_live_performance([intent('g1'), intent('h1'), intent('i1')], bad + beyond + oversold, owner=OWNER)
    codes = {a['code'] for a in report['anomalies']}
    assert codes == {'fill_out_of_range', 'fill_beyond_limit', 'sold_more_than_held'}
    assert report['open_positions'] == {}


def test_concentration_uses_open_cost_and_sector_map():
    rows = [order('j1', 'buy', '2026-12-01', 1000, 30, 1000, 30000),
            order('k1', 'buy', '2026-12-01', 1000, 10, 1000, 10000)]
    report = build_live_performance([intent('j1', '2330', state='holding'), intent('k1', '2317', state='holding')],
                                    rows, owner=OWNER, sectors={'2330': '半導體業'})
    weights = report['sector_cost_weights']
    assert weights['半導體業'] == pytest.approx(30043 / 40063)
    assert weights['unknown'] == pytest.approx(10020 / 40063)


def test_moving_average_cost_across_days():
    rows = [order('m1', 'buy', '2026-12-01', 1000, 100, 1000, 100000),
            order('m1', 'sell', '2026-12-02', 1000, 110, 500, 55000),
            order('m1', 'buy', '2026-12-02', 1000, 90, 500, 45000),
            order('m1', 'sell', '2026-12-03', 1000, 100, 1000, 100000)]
    report = build_live_performance([intent('m1', shares=1500)], rows, owner=OWNER)
    assert report['realized_by_session']['trades'] == 2
    assert report['closed_trades']['trades'] == 1
    assert report['open_positions'] == {}
    assert report['execution']['intent_buy_completion'] == pytest.approx(1.0)
    json.dumps(report, allow_nan=False)


def test_integrity_failure_returns_no_numbers(monkeypatch):
    from app.trading import live_ledger
    monkeypatch.setattr(live_ledger, 'snapshot', lambda: ('row_changed', {}, []))
    assert read_live_performance(OWNER) == {'status': 'integrity_error', 'reason': 'row_changed',
                                            'scope': 'system_orders_settled_fills_estimated_fees'}
