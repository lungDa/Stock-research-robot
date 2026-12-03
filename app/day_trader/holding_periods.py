"""Offline fixed-horizon exit research; never submits orders."""
from datetime import timedelta
from decimal import Decimal

from app.day_trader.signals import analyze
from app.day_trader.tick_costs import SLIPPAGE_BPS, round_trip_tick_costs
from app.services.freshness import TAIPEI
from app.trading.fee_model import fee_breakdown

HORIZONS = (5, 15, 30, 60)


SHARES = 1000
WINDOW_BARS = max(HORIZONS) // 5


def _breakout_windows(symbol, bars):
    """Yield (signal index, window, exclusion reason) for matched research."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol required")
    for i, bar in enumerate(bars):
        if bar.timestamp.utcoffset() is None:
            raise ValueError("expected timezone-aware bar timestamps")
        if i:
            prior = bars[i - 1].timestamp
            if (bar.timestamp - prior != timedelta(minutes=5)
                    or bar.timestamp.astimezone(TAIPEI).date() != prior.astimezone(TAIPEI).date()):
                raise ValueError("expected consecutive bars within one session")
    analyze(symbol, bars)
    for i in range(20, len(bars)):
        if analyze(symbol, bars[i-20:i+1])["signal"] != "BREAKOUT_WATCH":
            continue
        window = bars[i+1:i+1+WINDOW_BARS]
        if len(window) != WINDOW_BARS:
            yield i, window, "incomplete"
        elif any(bar.volume <= 0 for bar in window):
            yield i, window, "illiquid"
        else:
            yield i, window, None


def _net_by_slippage(entry, exit_price):
    entry, exit_price = Decimal(str(entry)), Decimal(str(exit_price))
    net = {}
    for bps in SLIPPAGE_BPS:
        stress = Decimal(bps) / 10000
        buy = fee_breakdown(entry * (1 + stress), SHARES, "BUY", "STOCK")
        sell = fee_breakdown(exit_price * (1 - stress), SHARES, "SELL", "STOCK")
        net[str(bps)] = str(buy["net_cash"] + sell["net_cash"])
    return net


def compare_holding_periods(symbol, bars):
    """Compare identical signals with a complete 60-minute execution window.

    Independent hypothetical trades may overlap; totals are not portfolio returns.
    All horizons use the next bar open and the horizon's final bar close.
    """
    results = {str(h): [] for h in HORIZONS}
    excluded = {"incomplete": 0, "illiquid": 0}
    for i, window, reason in _breakout_windows(symbol, bars):
        if reason:
            excluded[reason] += 1
            continue
        for h in HORIZONS:
            end = window[h // 5 - 1]
            row = {
                "signal_end": bars[i].timestamp.isoformat(),
                "exit_end": end.timestamp.isoformat(),
                "net_twd": _net_by_slippage(window[0].open, end.close),
            }
            costs = round_trip_tick_costs(symbol, end.timestamp, window[0].open, end.close, SHARES)
            if costs is not None:
                row["tick_costs_by_slippage_bps"] = costs
            results[str(h)].append(row)
    return {"tradable": False, "shares": SHARES, **excluded, "horizons": results}
