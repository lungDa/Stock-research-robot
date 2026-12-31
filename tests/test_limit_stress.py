from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.day_trader.limit_stress import limit_stress
from app.day_trader.signals import Bar
from app.day_trader.tick_costs import round_trip_tick_costs
from app.services.freshness import TAIPEI

DAY, NEXT = date(2026, 3, 2), date(2026, 3, 3)


def _bars(day, prices):
    """(open, high) per five-minute bar; low and close follow the open."""
    start = datetime(day.year, day.month, day.day, 9, 5, tzinfo=TAIPEI)
    return [Bar(start + timedelta(minutes=5 * i), o, h, o, o, 1000) for i, (o, h) in enumerate(prices)]


def _row(bars, signal, exit_, price):
    return {'signal_end': bars[signal].timestamp.isoformat(), 'exit_end': bars[exit_].timestamp.isoformat(),
            'tick_costs_by_slippage_bps': round_trip_tick_costs(
                '2330.TW', bars[exit_].timestamp, bars[signal + 1].open, price, 1000)}


def _net(report, side):
    return report['by_slippage_bps_per_side']['0']['x'][side]


def test_limit_up_entry_is_dropped_from_every_strategy():
    bars = _bars(DAY, [(108, 108), (110, 110), (109, 110), (108, 109)])
    rows = {'x': [_row(bars, 0, 2, 109)], 'y': [_row(bars, 0, 3, 108)]}
    report = limit_stress('2330.TW', {DAY: bars}, {DAY: 100}, rows)
    assert report['limit_up_entries'] == 1 and _net(report, 'with_price_limits')['trades'] == 0
    assert _net(report, 'filled_as_replayed')['trades'] == 1
    # The same prices with a higher reference are ordinary trades: nothing changes.
    report = limit_stress('2330.TW', {DAY: bars}, {DAY: 104}, rows)
    assert _net(report, 'with_price_limits') == _net(report, 'filled_as_replayed')


def test_locked_exit_waits_for_an_open_above_the_limit_without_looking_inside_a_bar():
    # Bars 2 and 3 open locked and trade up later: only bar 4's open proves that a sell can fill.
    bars = _bars(DAY, [(95, 95), (95, 95), (90, 93), (90, 93), (92, 93)])
    report = limit_stress('2330.TW', {DAY: bars}, {DAY: 100}, {'x': [_row(bars, 0, 2, 90)]})
    assert report['delayed_exits'] == 1 and report['overnight_exits'] == 0
    expected = round_trip_tick_costs('2330.TW', bars[4].timestamp, 95, 92, 1000)['0']['net_twd']
    assert _net(report, 'with_price_limits')['net_twd'] == expected


def test_a_float_exit_price_exactly_at_the_limit_is_locked():
    bars = _bars(DAY, [(48, 48), (48, 48), (45.1, 45.1), (45.5, 45.5)])   # 50.1 gives 45.1.
    row = {**_row(bars, 0, 2, 45.1), 'exit_price': 45.1}
    assert limit_stress('2330.TW', {DAY: bars}, {DAY: 50.1}, {'x': [row]})['delayed_exits'] == 1


def test_overnight_exit_checks_the_next_days_own_limit_and_unsold_is_counted():
    bars = _bars(DAY, [(95, 95), (95, 95), (90, 90)])
    after = _bars(NEXT, [(81, 81), (80.9 + .1, 81), (82, 83)])
    rows = {'x': [_row(bars, 0, 2, 90)]}
    report = limit_stress('2330.TW', {DAY: bars, NEXT: after}, {DAY: 100, NEXT: 90}, rows)
    assert report['overnight_exits'] == 1
    assert _net(report, 'with_price_limits')['net_twd'] == round_trip_tick_costs(
        '2330.TW', after[2].timestamp, 95, 82, 1000)['0']['net_twd']
    alone = limit_stress('2330.TW', {DAY: bars}, {DAY: 100}, rows)
    assert alone['unsold'] == 1 and _net(alone, 'with_price_limits')['trades'] == 0
    assert _net(alone, 'filled_as_replayed')['trades'] == 1
    assert _net(alone, 'same_trades_as_replayed')['trades'] == 0


@pytest.mark.parametrize('references', [{}, {NEXT: 100}])
def test_a_day_without_a_reference_is_left_out_of_both_sides(references):
    bars = _bars(DAY, [(95, 95), (95, 95), (96, 96)])
    report = limit_stress('2330.TW', {DAY: bars}, references, {'x': [_row(bars, 0, 2, 96)]})
    assert report['unknown_reference'] == 1 and _net(report, 'filled_as_replayed')['trades'] == 0


def test_margin_treats_prices_near_the_limit_as_locked():
    bars = _bars(DAY, [(95, 95), (95, 95), (90.5, 90.5), (92, 92)])
    rows = {'x': [_row(bars, 0, 2, 90.5)]}
    assert limit_stress('2330.TW', {DAY: bars}, {DAY: 100}, rows)['delayed_exits'] == 0
    assert limit_stress('2330.TW', {DAY: bars}, {DAY: 100}, rows, Decimal('.01'))['delayed_exits'] == 1


def test_report_refuses_the_registered_forward_cohort(tmp_path):
    from scripts.report_limit_stress import report
    with pytest.raises(ValueError):
        report(tmp_path, date(2027, 1, 1))


def test_archive_loading_keeps_the_opening_bar_for_sells_and_marks_gaps(tmp_path):
    from scripts.report_limit_stress import load
    lines = ['Datetime,Open,High,Low,Close,Volume']
    for day, price in (('2026-03-02', 100), ('2026-03-03', 101), ('2026-03-04', 80), ('2026-03-05', 81)):
        lines += [f'{day} 09:00:00+08:00,{price},{price},{price},{price},0'] * (day != '2026-03-05')
        lines += [f'{day} 09:10:00+08:00,{price},{price},{price},{price},5000']
    path = tmp_path / '2330.csv'
    path.write_text('\n'.join(lines))
    sessions, traded, references, unjudged = load(path, date(2026, 3, 5))
    assert [bar.timestamp.minute for bar in traded[NEXT]] == [5, 15]   # 09:00 and 09:10 bars.
    assert [bar.volume for bar in sessions[NEXT][:3]] == [0, 5000, 0]   # Gaps are flat and empty.
    assert references == {NEXT: 100, date(2026, 3, 5): 80} and unjudged == 1   # 101 to 80 is no 10% day.
    assert date(2026, 3, 5) not in sessions and len(traded[date(2026, 3, 5)]) == 1
