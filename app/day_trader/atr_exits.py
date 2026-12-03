"""Offline comparison of ATR-sized exits for the long-breakout research signal."""
from decimal import Decimal

from app.day_trader.holding_periods import SHARES, _breakout_windows, _net_by_slippage
from app.day_trader.tick_costs import round_trip_tick_costs, tick_net_by_slippage

ATR_PERIOD = 14
STOP_MULTIPLIERS = tuple(map(Decimal, ("1", "1.5", "2")))
TARGET_MULTIPLIERS = tuple(map(Decimal, ("1.5", "2", "3")))


def wilder_atr(bars):
    """ATR(14) aligned to input bars; the first 13 bars have no estimate.

    Accepts prevalidated OHLC bars. The first true range is high minus low;
    later ranges include gaps to the previous close.
    """
    previous_close = None
    seed = Decimal(0)
    atr = None
    for i, bar in enumerate(bars):
        high, low, close = map(lambda price: Decimal(str(price)), (bar.high, bar.low, bar.close))
        tr = high - low
        if previous_close is not None:
            tr = max(tr, abs(high - previous_close), abs(low - previous_close))
        previous_close = close
        if i < ATR_PERIOD:
            seed += tr
            if i + 1 == ATR_PERIOD:
                atr = seed / ATR_PERIOD
        else:
            atr = (atr * (ATR_PERIOD - 1) + tr) / ATR_PERIOD
        yield atr


def _exit_fill(window, initial_stop, target, *, trail_distance=None):
    stop = initial_stop
    for i, bar in enumerate(window):
        open_, high, low = (Decimal(str(price)) for price in (bar.open, bar.high, bar.low))
        if open_ <= stop:
            return bar, open_, "stop_open", stop
        if open_ >= target:
            # A favorable gap gets no improvement above the target.
            return bar, target, "target_open", stop
        if low <= stop:  # When OHLC cannot establish order, assume the stop hit first.
            return bar, stop, "stop", stop
        if high >= target:
            return bar, target, "target", stop
        if i == len(window) - 1:
            return bar, Decimal(str(bar.close)), "timeout", stop
        if trail_distance is not None:
            # Only update after this bar survives; its high cannot stop out its own low.
            stop = max(stop, high - trail_distance)


def _trade_row(symbol, signal_bar, window, entry, atr, target, outcome, baseline, tick_baseline):
    bar, fill, exit_reason, active_stop = outcome
    row = {
        "signal_end": signal_bar.timestamp.isoformat(),
        "entry_bar_end": window[0].timestamp.isoformat(),
        "exit_end": bar.timestamp.isoformat(),
        "exit_reason": exit_reason,
        "entry_price": str(entry),
        "exit_price": str(fill),
        "atr": str(atr),
        "stop_price": str(active_stop),
        "target_price": str(target),
        "net_twd": _net_by_slippage(entry, fill),
        "baseline_60m_net_twd": baseline.copy(),
    }
    costs = round_trip_tick_costs(symbol, bar.timestamp, entry, fill, SHARES)
    if costs is not None:
        row["tick_costs_by_slippage_bps"] = costs
        row["baseline_60m_tick_net_twd"] = tick_baseline.copy()
    return row


def _compare_modes(symbol, bars, *, include_trailing):
    combinations = [(stop, target) for stop in STOP_MULTIPLIERS for target in TARGET_MULTIPLIERS]
    variants = {f"{stop}/{target}": [] for stop, target in combinations}
    trailing = {key: [] for key in variants} if include_trailing else None
    excluded = {"incomplete": 0, "illiquid": 0, "unusable_atr": 0}
    atr_values = wilder_atr(bars)
    atr_index = -1
    for i, window, reason in _breakout_windows(symbol, bars):
        if reason:
            excluded[reason] += 1
            continue
        while atr_index < i:
            atr = next(atr_values)
            atr_index += 1
        entry = Decimal(str(window[0].open))
        if atr is None or atr <= 0 or entry - atr * max(STOP_MULTIPLIERS) <= 0:
            excluded["unusable_atr"] += 1
            continue

        last = window[-1]
        baseline = _net_by_slippage(entry, last.close)
        baseline_costs = round_trip_tick_costs(symbol, last.timestamp, entry, last.close, SHARES)
        tick_baseline = tick_net_by_slippage(baseline_costs) if baseline_costs is not None else None
        for stop_mult, target_mult in combinations:
            key = f"{stop_mult}/{target_mult}"
            distance = atr * stop_mult
            stop, target = entry - distance, entry + atr * target_mult
            fixed = _trade_row(symbol, bars[i], window, entry, atr, target,
                               _exit_fill(window, stop, target), baseline, tick_baseline)
            variants[key].append(fixed)
            if trailing is not None:
                trail = _trade_row(symbol, bars[i], window, entry, atr, target,
                                   _exit_fill(window, stop, target, trail_distance=distance),
                                   baseline, tick_baseline)
                trail["initial_stop_price"] = str(stop)
                trail["fixed_atr_net_twd"] = fixed["net_twd"].copy()
                if "tick_costs_by_slippage_bps" in fixed:
                    trail["fixed_atr_tick_net_twd"] = tick_net_by_slippage(fixed["tick_costs_by_slippage_bps"])
                trailing[key].append(trail)

    common = {"tradable": False, "shares": SHARES, "atr_period": ATR_PERIOD, **excluded}
    fixed_result = {"scope": "historical_5m_atr_exit_comparison", **common, "variants": variants}
    trailing_result = None if trailing is None else {
        "scope": "historical_5m_atr_trailing_comparison",
        **common,
        "variants": trailing,
    }
    return fixed_result, trailing_result


def compare_atr_exits(symbol, bars):
    """Evaluate nine fixed ATR pairs on identical completed five-minute windows."""
    return _compare_modes(symbol, bars, include_trailing=False)[0]


def compare_atr_exit_modes(symbol, bars):
    """Return matched fixed and trailing ATR results in a single research pass.

    Both enter at the next open with the ATR known at the signal close. Trailing
    uses that same ATR distance from the highest completed high since entry;
    the stop only tightens and updates take effect on the following bar.
    """
    return _compare_modes(symbol, bars, include_trailing=True)
