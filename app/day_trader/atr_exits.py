"""Offline comparison of ATR-sized exits for the long-breakout research signal."""
from decimal import Decimal

from app.day_trader.holding_periods import SHARES, _breakout_windows, _net_by_slippage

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


def _exit_fill(window, stop, target):
    for bar in window:
        open_, high, low = (Decimal(str(price)) for price in (bar.open, bar.high, bar.low))
        if open_ <= stop:
            return bar, open_, "stop_open"
        if open_ >= target:
            # A favorable gap gets no improvement above the target.
            return bar, target, "target_open"
        if low <= stop:  # When OHLC cannot establish order, assume the stop hit first.
            return bar, stop, "stop"
        if high >= target:
            return bar, target, "target"
    return window[-1], Decimal(str(window[-1].close)), "timeout"


def compare_atr_exits(symbol, bars):
    """Evaluate all nine ATR pairs on identical completed five-minute windows.

    Size the barriers with ATR known at signal close; anchor them to the next
    bar open and keep them fixed after entry (not a trailing stop).
    """
    combinations = [(stop, target) for stop in STOP_MULTIPLIERS for target in TARGET_MULTIPLIERS]
    variants = {f"{stop}/{target}": [] for stop, target in combinations}
    excluded = {"incomplete": 0, "illiquid": 0, "unusable_atr": 0}
    atr_values = None
    for i, window, reason in _breakout_windows(symbol, bars):
        if reason:
            excluded[reason] += 1
            continue
        if atr_values is None:
            atr_values = wilder_atr(bars)
            atr_index = -1
        while atr_index < i:
            atr = next(atr_values)
            atr_index += 1
        entry = Decimal(str(window[0].open))
        if atr is None or atr <= 0 or entry - atr * max(STOP_MULTIPLIERS) <= 0:
            excluded["unusable_atr"] += 1
            continue

        last = window[-1]
        baseline = _net_by_slippage(entry, last.close)
        for stop_mult, target_mult in combinations:
            stop, target = entry - atr * stop_mult, entry + atr * target_mult
            bar, fill, exit_reason = _exit_fill(window, stop, target)
            variants[f"{stop_mult}/{target_mult}"].append({
                "signal_end": bars[i].timestamp.isoformat(),
                "entry_bar_end": window[0].timestamp.isoformat(),
                "exit_end": bar.timestamp.isoformat(),
                "exit_reason": exit_reason,
                "entry_price": str(entry),
                "exit_price": str(fill),
                "atr": str(atr),
                "stop_price": str(stop),
                "target_price": str(target),
                "net_twd": _net_by_slippage(entry, fill),
                "baseline_60m_net_twd": baseline,
            })
    return {
        "scope": "historical_5m_atr_exit_comparison",
        "tradable": False,
        "shares": SHARES,
        "atr_period": ATR_PERIOD,
        **excluded,
        "variants": variants,
    }
