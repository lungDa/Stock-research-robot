import json
from decimal import Decimal
from types import SimpleNamespace as Row

import pytest

from app.trading.live_performance import build_live_performance, estimated_fees, read_live_performance

OWNER = 'Uowner'


def intent(id, symbol='2330', shares=1000, state='done', owner=OWNER, kind='STOCK'):
    return Row(id=id, owner=owner, state=state,
               payload=json.dumps({'symbol': symbol, 'kind': kind, 'shares': shares, 'buy_price': '100.00'}))


def order(intent_id, side, day, shares, price, filled, value, state='closed', board='regular', symbol='2330'):
    return Row(request_id=f'{intent_id}{side}{day}{board}', intent_id=intent_id, side=side, board=board,
               trade_date=day, symbol=symbol, shares=shares, price=str(price), state=state,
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
    assert report['realized_events']['trades'] == 1
    assert report['open_positions']['2330']['shares'] == 600
    assert report['execution']['sell']['aggregate_fill_ratio'] == pytest.approx(0.4)


def test_not_filled_and_other_owner_are_not_trades():
    rows = [order('c1', 'buy', '2026-12-01', 1000, 50, 0, 0), order('d1', 'buy', '2026-12-01', 1000, 50, 1000, 50000)]
    report = build_live_performance([intent('c1'), intent('d1', owner='Uother')], rows, owner=OWNER)
    assert report['closed_trades']['trades'] == 0 and report['realized_events']['trades'] == 0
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
            order('k1', 'buy', '2026-12-01', 1000, 10, 1000, 10000, symbol='2317')]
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
    assert report['realized_events']['trades'] == 2
    assert report['closed_trades']['trades'] == 1
    assert report['open_positions'] == {}
    assert report['execution']['intent_buy_completion'] == pytest.approx(1.0)
    json.dumps(report, allow_nan=False)


def test_integrity_failure_returns_no_numbers(monkeypatch):
    from app.trading import live_ledger
    monkeypatch.setattr(live_ledger, 'snapshot', lambda: ('row_changed', {}, []))
    assert read_live_performance(OWNER) == {'status': 'integrity_error', 'reason': 'row_changed',
                                            'scope': 'system_orders_settled_fills_estimated_fees'}


def test_completion_counts_unfilled_intents_once():
    rows = [order('n1', 'buy', '2026-12-01', 1000, 50, 1000, 50000),
            order('n2', 'buy', '2026-12-01', 1000, 50, 0, 0),
            order('n2', 'buy', '2026-12-02', 1000, 50, 0, 0),
            order('n3', 'buy', '2026-12-01', 1000, 50, 500, 25000)]
    report = build_live_performance([intent('n1', state='holding'), intent('n2', state='active'),
                                     intent('n3', state='holding')], rows, owner=OWNER)
    assert report['execution']['intent_buy_completion'] == pytest.approx(0.5)
    assert report['execution']['buy']['aggregate_fill_ratio'] == pytest.approx(1500 / 4000)


def test_anomalous_intent_contributes_nothing():
    oversold = [order('p1', 'sell', '2026-12-01', 100, 50, 100, 5000)]
    report = build_live_performance([intent('p1')], oversold, owner=OWNER)
    assert report['anomalies'] == [{'intent': 'p1', 'code': 'sold_more_than_held'}]
    assert report['execution']['sell'] == {'filled_orders': 0, 'value_weighted_improvement_bps': None,
                                           'aggregate_fill_ratio': None, 'close_paired_orders': 0,
                                           'close_unpaired_orders': 0, 'value_weighted_slippage_vs_close_bps': None}
    assert report['execution']['intent_buy_completion'] is None


@pytest.mark.parametrize('payload,code', [
    (json.dumps([1]), 'payload_not_object'), (json.dumps({'symbol': '2330', 'shares': 1}), 'payload_kind'),
    (json.dumps({'symbol': '2330', 'kind': 'BOND', 'shares': 1}), 'payload_kind'),
    (json.dumps({'kind': 'STOCK', 'shares': 1}), 'payload_symbol'), ('{', 'payload_unreadable')])
def test_bad_payloads_are_isolated(payload, code):
    good = intent('q2', state='holding')
    bad = Row(id='q1', owner=OWNER, state='done', payload=payload)
    rows = [order('q1', 'buy', '2026-12-01', 100, 50, 100, 5000), order('q2', 'buy', '2026-12-01', 100, 50, 100, 5000)]
    report = build_live_performance([bad, good], rows, owner=OWNER)
    assert report['anomalies'] == [{'intent': 'q1', 'code': code}]
    assert report['open_positions']['2330']['shares'] == 100


def test_bad_orders_are_isolated():
    cases = {
        'r1': (order('r1', 'hold', '2026-12-01', 100, 50, 0, 0), 'order_side_or_state'),
        'r2': (order('r2', 'sell', '2026-12-01', 100, 0, 0, 0), 'order_price_or_shares'),
        'r3': (order('r3', 'buy', 'yesterday', 100, 50, 0, 0), 'order_date'),
        'r4': (order('r4', 'buy', '2026-12-01', 2000, 50, 2000, 100000), 'bought_more_than_intended'),
    }
    mismatched = order('r5', 'buy', '2026-12-01', 100, 50, 100, 5000)
    mismatched.symbol = '2317'
    report = build_live_performance([intent(k) for k in [*cases, 'r5']], [o for o, _ in cases.values()] + [mismatched],
                                    owner=OWNER)
    assert {a['intent']: a['code'] for a in report['anomalies']} == {
        **{k: code for k, (_, code) in cases.items()}, 'r5': 'order_symbol_mismatch'}


def test_moving_average_cost_exact_amounts():
    rows = [order('s1', 'buy', '2026-12-01', 1000, 100, 1000, 100000),
            order('s1', 'sell', '2026-12-02', 1000, 110, 500, 55000),
            order('s1', 'buy', '2026-12-02', 1000, 90, 500, 45000),
            order('s1', 'sell', '2026-12-03', 1000, 100, 1000, 100000)]
    report = build_live_performance([intent('s1', shares=1500)], rows, owner=OWNER)
    # Day 1 cost 100,000 + 143. Day 2 sells half: 55,000 - 78 - 165 - 50,071.5 = 4,685.5;
    # then buys 45,000 + 64 -> 500 + 500 shares cost 50,071.5 + 45,064. Day 3: 100,000 - 143 - 300 - 95,135.5.
    assert report['realized_events']['net_twd'] == str(Decimal('4685.5') + Decimal('4421.5'))
    assert report['closed_trades']['net_twd'] == '9107.0'


def test_same_session_events_report_their_basis():
    rows = [order('t1', 'buy', '2026-12-01', 100, 50, 100, 5000), order('t1', 'sell', '2026-12-02', 100, 60, 100, 6000),
            order('t2', 'buy', '2026-12-01', 100, 50, 100, 5000), order('t2', 'sell', '2026-12-02', 100, 50, 100, 5000)]
    report = build_live_performance([intent('t1', shares=100), intent('t2', shares=100)], rows, owner=OWNER)
    events = report['realized_events']
    assert events['trades'] == 2 and events['exit_times'] == 1 and events['wins'] == 1 and events['losses'] == 1
    assert events['max_consecutive_losses'] is None


def test_compact_dates_and_blank_symbols_are_rejected():
    rows = [order('u1', 'buy', '2026-12-02', 100, 50, 100, 5000), order('u1', 'sell', '20261201', 100, 95, 100, 9500)]
    blank = order('u2', 'buy', '2026-12-01', 100, 50, 100, 5000, symbol='')
    report = build_live_performance([intent('u1', shares=100), intent('u2', shares=100)], rows + [blank], owner=OWNER)
    assert {a['intent']: a['code'] for a in report['anomalies']} == {'u1': 'order_date', 'u2': 'order_symbol_mismatch'}
    assert report['realized_events']['trades'] == 0


def test_fills_are_paired_with_the_session_close():
    from app.trading.live_performance import session_closes
    rows = [order('s1', 'buy', '2026-12-01', 1000, 100, 1000, 99500),      # avg 99.5 vs close 99 -> +50.5 bps worse
            order('s1', 'sell', '2026-12-02', 1000, 105, 1000, 105000),    # avg 105 vs close 106 -> +94.3 bps worse
            order('s2', 'buy', '2026-12-03', 1000, 50, 1000, 50000, symbol='2317')]
    intents = [intent('s1'), intent('s2', symbol='2317')]
    stored = {'recommendations:prices:TW:2026-12-01': {'2330': {'date': '2026-12-01', 'close': 99}},
              'recommendations:prices:TW:2026-12-02': {'2330': {'date': '2026-12-02', 'close': 106},
                                                       '_meta': {'complete': True}},
              'recommendations:prices:TW:2026-12-03': {'2317': {'date': '2026-12-02', 'close': 50}}}  # wrong date
    asked = []

    def read_many(keys):
        asked.extend(keys)
        return {k: stored.get(k) for k in keys}
    closes, status = session_closes(intents, rows, OWNER, read_many=read_many)
    assert sorted(asked) == sorted(stored) and status == 'ok'
    report = build_live_performance(intents, rows, owner=OWNER, closes=closes)
    buy, sell = report['execution']['buy'], report['execution']['sell']
    assert buy['close_paired_orders'] == 1 and buy['close_unpaired_orders'] == 1
    assert buy['value_weighted_slippage_vs_close_bps'] == pytest.approx((99.5 - 99) / 99 * 10000)
    assert sell['value_weighted_slippage_vs_close_bps'] == pytest.approx((106 - 105) / 106 * 10000)
    # Order by order: each settled fill next to its own session close (newest last).
    fills = report['recent_fills']
    assert [(f['date'], f['side'], f['close']) for f in fills] == [
        ('2026-12-01', 'buy', '99'), ('2026-12-02', 'sell', '106'), ('2026-12-03', 'buy', None)]
    assert fills[0]['average'] == '99.5000' and fills[0]['slippage_vs_close_bps'] == pytest.approx(50.505, abs=1e-3)
    assert fills[2]['slippage_vs_close_bps'] is None
    from app.trading.live_report_text import format_report
    text = format_report(report)
    assert '最近成交（均價對當日收盤，正＝較差）：' in text
    assert '12-01 2330 買 1,000 股 均價 99.50｜收盤 99.00｜+50.5 bps' in text
    assert '12-03 2317 買 1,000 股 均價 50.00｜沒有收盤價可比' in text
    # Without prices the ledger figures are unchanged and nothing is paired.
    plain = build_live_performance(intents, rows, owner=OWNER)
    assert plain['execution']['buy']['value_weighted_slippage_vs_close_bps'] is None
    assert plain['closed_trades'] == report['closed_trades']


def test_owner_report_text_shows_concentration_and_shadow_verdict():
    from app.trading.live_entry_risk import evaluate
    from app.trading.live_report_text import format_report
    rows = [order('t1', 'buy', '2026-12-01', 1000, 100, 1000, 100000),
            order('t2', 'buy', '2026-12-01', 1000, 50, 1000, 50000, symbol='2317')]
    report = build_live_performance([intent('t1', state='holding'), intent('t2', symbol='2317', state='holding')],
                                    rows, owner=OWNER)
    text = format_report(report, evaluate(report))
    assert '2330 1,000 股' in text and '67%' in text and '33%' in text
    assert text.index('2330') < text.index('2317')  # Largest first.
    assert '風控（只記錄不擋單）：未觸發' in text
    assert format_report({'status': 'integrity_error'}).startswith('績效暫時無法計算')


@pytest.mark.parametrize('days,reads', [(80, 1), (81, 2), (161, 3)])
def test_close_reads_respect_the_key_limit(days, reads):
    from datetime import date, timedelta
    from app.trading.live_performance import session_closes
    start = date(2026, 1, 1)
    rows = [order('k1', 'buy', (start + timedelta(days=i)).isoformat(), 1, 100, 1, 100) for i in range(days)]
    calls = []

    def read_many(keys):
        assert len(keys) <= 80  # Same limit as app.db.get_many.
        calls.append(len(keys))
        return {}
    closes, status = session_closes([intent('k1', shares=10**6, state='active')], rows, OWNER, read_many=read_many)
    assert len(calls) == reads and sum(calls) == days and status == 'ok'


def test_failed_close_read_is_reported_not_hidden():
    from app.trading.live_performance import session_closes
    from app.trading.live_report_text import format_report
    rows = [order('u1', 'buy', '2026-12-01', 1000, 100, 1000, 100000)]

    def broken(keys):
        raise RuntimeError('db down')
    closes, status = session_closes([intent('u1', state='holding')], rows, OWNER, read_many=broken)
    assert status == 'unavailable' and closes == {}
    report = build_live_performance([intent('u1', state='holding')], rows, owner=OWNER, closes=closes)
    report['execution']['close_prices'] = status
    assert '收盤價暫時讀不到' in format_report(report)


def test_partial_ledger_is_never_shown_as_certain():
    from app.trading.live_entry_risk import evaluate
    from app.trading.live_report_text import format_report
    oversold = [order('p9', 'sell', '2026-12-01', 100, 50, 100, 5000)]
    report = build_live_performance([intent('p9')], oversold, owner=OWNER)
    text = format_report(report, evaluate(report))
    assert '1 筆帳本異常未計入' in text and '可驗證紀錄中沒有已結算持倉' in text and '目前沒有持倉' not in text
    assert '資料不完整，僅依有效帳本試算' in text


def test_recent_fills_follow_settlement_order_within_a_session():
    a = order('r1', 'buy', '2026-12-01', 1000, 100, 1000, 100000, symbol='2330')
    b = order('r2', 'buy', '2026-12-01', 1000, 50, 1000, 50000, symbol='1101')
    a.updated_at, b.updated_at = 2.0, 1.0       # 1101 settled first, though it sorts first by code too
    c = order('r3', 'buy', '2026-12-01', 1000, 60, 1000, 60000, symbol='0050')
    c.updated_at = 3.0                          # settled last although its code sorts first
    report = build_live_performance([intent('r1', state='holding'), intent('r2', symbol='1101', state='holding'),
                                     intent('r3', symbol='0050', state='holding')], [a, b, c], owner=OWNER)
    assert [f['symbol'] for f in report['recent_fills']] == ['1101', '2330', '0050']
    assert all('_at' not in f for f in report['recent_fills'])


def _bars(day, low, high, vwap, symbol='2330', market='TW'):
    return {(market, day, symbol): {'low': low, 'high': high, 'vwap': vwap}}


def test_simulated_touch_fill_pairs_with_real_fills(monkeypatch):
    """06: buy at limit L counts as touched when the day's low reached L, through when it went below."""
    from app.day_trader import intraday
    monkeypatch.setattr(intraday, 'complete', lambda summary, day: bool(summary))
    rows = [order('s1', 'buy', '2026-12-01', 1000, 100, 1000, 99800),   # through, filled
            order('s1', 'sell', '2026-12-02', 1000, 110, 0, 0),          # high 110: touched, not filled
            order('s1', 'sell', '2026-12-03', 1000, 110, 0, 0),          # high 109: not touched
            order('s1', 'sell', '2026-12-04', 1000, 110, 0, 0),          # no bars stored
            order('s1', 'buy', '2026-12-04', 100, 100, 0, 0, board='odd')]
    bars = {**_bars('2026-12-01', 99.5, 101, 100.2), **_bars('2026-12-02', 105, 110, 107),
            **_bars('2026-12-03', 104, 109, 106)}
    report = build_live_performance([intent('s1', state='holding')], rows, owner=OWNER, bars=bars)
    sim = report['simulation']
    assert sim['outcomes']['both_filled'] == 1 and sim['outcomes']['touched_unfilled'] == 1
    assert sim['outcomes']['not_touched'] == 1 and sim['outcomes']['no_bars'] == 1
    assert sim['outcomes']['unsupported'] == 1
    assert sim['paired_orders'] == 3 and sim['settled_orders'] == 5
    # Paid 99.80 vs VWAP 100.20 on a buy: better for us, positive.
    assert sim['value_weighted_fill_vs_vwap_bps']['buy'] == pytest.approx(0.4 / 100.2 * 10000)
    assert sim['value_weighted_fill_vs_vwap_bps']['sell'] is None
    assert [r['outcome'] for r in sim['recent']][0] == 'both_filled'


def test_simulation_flags_fill_without_touch_and_skips_refused_orders(monkeypatch):
    from app.day_trader import intraday
    monkeypatch.setattr(intraday, 'complete', lambda summary, day: bool(summary))
    refused = order('t1', 'buy', '2026-12-02', 1000, 50, 0, 0)
    refused.report_status = 10
    rows = [order('t1', 'buy', '2026-12-01', 1000, 50, 1000, 50000), refused]
    bars = {**_bars('2026-12-01', 50.5, 52, 51), **_bars('2026-12-02', 49, 52, 51)}
    sim = build_live_performance([intent('t1', state='holding')], rows, owner=OWNER, bars=bars)['simulation']
    assert sim['outcomes']['filled_not_touched'] == 1 and sim['outcomes']['not_live'] == 1
    assert sim['paired_orders'] == 1


def test_simulation_is_empty_without_bars():
    rows = [order('u9', 'buy', '2026-12-01', 1000, 100, 1000, 99800)]
    sim = build_live_performance([intent('u9', state='holding')], rows, owner=OWNER)['simulation']
    assert sim['settled_orders'] == 0 and sim['recent'] == []


def test_session_bars_reads_summary_keys_for_regular_orders():
    from app.trading.live_performance import session_bars
    two = Row(id='v1', owner=OWNER, state='done', payload=json.dumps({'symbol': '6488', 'market': 'TWO'}))
    rows = [order('v1', 'buy', '2026-12-01', 1000, 100, 1000, 99800, symbol='6488'),
            order('v1', 'buy', '2026-12-01', 10, 100, 10, 998, board='odd', symbol='6488'),
            order('v1', 'sell', '2026-12-02', 1000, 100, 0, 0, state='accepted', symbol='6488')]
    asked = []

    def read_many(keys):
        asked.extend(keys)
        return {k: {'low': 1} for k in keys}
    out = session_bars([two], rows, OWNER, read_many=read_many)
    assert list(out) == [('TWO', '2026-12-01', '6488')]
    assert len(asked) == 1 and '6488.TWO' in asked[0]


def test_report_text_shows_simulation_lines(monkeypatch):
    from app.day_trader import intraday
    from app.trading.live_report_text import format_report
    monkeypatch.setattr(intraday, 'complete', lambda summary, day: bool(summary))
    rows = [order('w1', 'buy', '2026-12-01', 1000, 100, 1000, 99800)]
    report = build_live_performance([intent('w1', state='holding')], rows, owner=OWNER,
                                    bars=_bars('2026-12-01', 99.5, 101, 100.2))
    text = format_report(report)
    assert '模擬對照（分鐘線觸價模型）：可比 1/1 筆｜都成交 1' in text
    assert '成交均價對當日均價：買 +39.9 bps｜賣 —（正＝較好）' in text
    assert '模擬對照' not in format_report(build_live_performance([intent('w1', state='holding')], rows, owner=OWNER))
