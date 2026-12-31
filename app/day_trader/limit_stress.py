"""Side report: what daily price limits would have done to replayed day trades.

The replay fills every order. This check runs after it, on the same trades, and never feeds back:
the registered v2 forward validation keeps its own rules (docs/DAY_TRADER_INTEGRATION.md).

A buy at an open on limit-up does not fill, so the signal is dropped from every strategy. A sell
at limit-down does not fill either; it then waits for the first later bar that opens above the
limit, also on following sessions. Both look at the fill price itself, not at the rest of the bar.
"""
from datetime import datetime
from decimal import Decimal

from app.day_trader.holding_periods import SHARES
from app.day_trader.performance import BPS_KEYS, metrics_for_rows
from app.day_trader.tick_costs import round_trip_tick_costs
from app.services.freshness import TAIPEI
from app.services.limit_fills import limit_prices


def _limits(references, day, margin):
    reference = references.get(day)
    if reference is None:
        return None
    down, up = limit_prices(reference, 'STOCK', day)
    return down * (1 + margin), up * (1 - margin)


def limit_stress(symbol, sessions, references, rows, margin=Decimal(0)):
    """Reprice already matched trades of one stock.

    sessions: {date: completed 5-minute bars that traded}, opening bar included; references: {date: the day's reference price, i.e.
    the previous close or the ex-date reference}; rows: {strategy: trades} as matched_exit_rows
    returns them. margin (such as 0.01) also treats prices that close to a limit as locked, for
    references that are not the official close. Trades on a day without a reference are left out
    of every side and counted. 'same_trades_as_replayed' holds the replayed result of exactly the
    trades that remain, so dropped or unsold trades cannot pass for a better average.
    """
    counts = {'unknown_reference': 0, 'limit_up_entries': 0, 'delayed_exits': 0,
              'overnight_exits': 0, 'unsold': 0}
    kept = {name: [] for name in rows}
    before = {name: [] for name in rows}
    same = {name: [] for name in rows}
    days = sorted(sessions)
    by_signal = {}
    for name, trades in rows.items():
        for row in trades:
            by_signal.setdefault(row['signal_end'], {})[name] = row
    for signal_end, trades in sorted(by_signal.items()):
        stamp = datetime.fromisoformat(signal_end).astimezone(TAIPEI)
        day, bars = stamp.date(), sessions[stamp.date()]
        limits = _limits(references, day, margin)
        if limits is None:
            counts['unknown_reference'] += 1
            continue
        entry = next(bar for bar in bars if bar.timestamp > stamp)
        for name, row in trades.items():
            before[name].append(row)
        if Decimal(str(entry.open)) >= limits[1]:
            counts['limit_up_entries'] += 1
            continue
        for name, row in trades.items():
            fill = _sell(row, day, days, sessions, references, margin)
            if fill == 'as_replayed':
                kept[name].append(row)
                same[name].append(row)
                continue
            if fill is None:
                counts['unsold'] += 1
                continue
            bar, price = fill
            counts['delayed_exits'] += 1
            counts['overnight_exits'] += bar.timestamp.astimezone(TAIPEI).date() != day
            costs = round_trip_tick_costs(symbol, bar.timestamp, entry.open, price, SHARES)
            if costs is None or any(case['status'] != 'modeled' for case in costs.values()):
                raise ValueError('cannot price a delayed exit')
            same[name].append(row)
            kept[name].append({**row, 'exit_end': bar.timestamp.isoformat(),
                               'tick_costs_by_slippage_bps': costs})
    return {'scope': 'day_trade_price_limit_stress', 'tradable': False, 'signals': len(by_signal), **counts,
            'by_slippage_bps_per_side': {bps: {name: {
                'filled_as_replayed': metrics_for_rows(before[name], bps),
                'same_trades_as_replayed': metrics_for_rows(same[name], bps),
                'with_price_limits': metrics_for_rows(kept[name], bps)} for name in rows}
                for bps in BPS_KEYS}}


def _sell(row, day, days, sessions, references, margin):
    """'as_replayed', a later (bar, price), or None when it never sells in the data."""
    exit_end = datetime.fromisoformat(row['exit_end'])
    price = Decimal(str(row.get('exit_price') or row['tick_costs_by_slippage_bps']['0']['sell_price']))
    if price > _limits(references, day, margin)[0]:
        return 'as_replayed'
    for current in days[days.index(day):]:
        limits = _limits(references, current, margin)
        for bar in sessions[current]:
            if (bar.timestamp > exit_end and limits is not None
                    and Decimal(str(bar.open)) > limits[0]):
                return bar, bar.open
    return None
