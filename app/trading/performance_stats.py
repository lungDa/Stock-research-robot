"""Shared trade statistics: win rate, expectancy, profit factor, drawdown, losing streaks.

Two entry points with explicit units:
- summarize_returns: per-trade fractional returns in exit order, compounded from 1.
- summarize_realized_pnl: realized TWD P&L events, summed from 0; events with the
  same exit time are merged before the drawdown is measured.
Drawdowns are positive numbers and include the starting point, so a first losing
trade counts. A breakeven trade ends a losing streak. Pure; no I/O.
"""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from math import isfinite


@dataclass(frozen=True)
class RealizedEvent:
    exit_at: datetime
    pnl_twd: Decimal
    trade_id: str = ""


def loss_streaks(values):
    """(max, current) consecutive losses; zero ends a streak."""
    longest = current = 0
    for value in values:
        current = current + 1 if value < 0 else 0
        longest = max(longest, current)
    return longest, current


def _profit_factor_status(wins, losses, n):
    if losses:
        return "defined"
    if wins:
        return "no_losses"
    return "all_flat" if n else "no_trades"


def _check_returns(returns):
    values = []
    for value in returns:
        if type(value) not in (int, float) or not isfinite(value) or value < -1:
            raise ValueError("returns must be finite and not below -100%")
        values.append(float(value))
    return values


def summarize_returns(returns):
    """Statistics for fractional returns (0.05 = +5%) of sequential, non-overlapping trades."""
    values = _check_returns(returns)
    n = len(values)
    wins = [v for v in values if v > 0]
    losses = [v for v in values if v < 0]
    gains, lost = sum(wins), -sum(losses)
    equity = peak = 1.0
    max_dd = 0.0
    for value in values:
        equity *= 1 + value
        peak = max(peak, equity)
        max_dd = max(max_dd, 1 - equity / peak if peak > 0 else 1.0)
    if not all(isfinite(v) for v in (equity, peak, gains, lost)) or (lost and not isfinite(gains / lost)):
        raise ValueError("return series overflowed")
    longest, current = loss_streaks(values)
    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": n - len(wins) - len(losses),
        "win_rate": len(wins) / n if n else None,
        "expectancy": sum(values) / n if n else None,
        "avg_win": gains / len(wins) if wins else None,
        "avg_loss": -lost / len(losses) if losses else None,
        "profit_factor": gains / lost if lost else None,
        "profit_factor_status": _profit_factor_status(wins, losses, n),
        "cumulative_return": equity - 1 if n else None,
        "max_drawdown": max_dd if n else None,
        "current_drawdown": (1 - equity / peak if peak > 0 else 1.0) if n else None,
        "capital_exhausted": equity <= 0,
        "max_consecutive_losses": longest,
        "current_consecutive_losses": current,
    }


def _finite_float(value):
    number = float(value)
    if not isfinite(number):
        raise ValueError("profit factor overflowed")
    return number


def summarize_realized_pnl(events):
    """Statistics for realized TWD P&L events (Decimal). Order within one exit time is unknown,
    so streaks are counted on merged exit times as well as per trade."""
    by_time = {}
    for event in events:
        pnl = event.pnl_twd
        if not isinstance(pnl, Decimal) or not pnl.is_finite():
            raise ValueError("pnl_twd must be a finite Decimal")
        if event.exit_at.utcoffset() is None:
            raise ValueError("exit_at must be timezone-aware")
        by_time.setdefault(event.exit_at, []).append(pnl)
    ordered = [sum(by_time[at], Decimal(0)) for at in sorted(by_time)]
    trades = [pnl for at in sorted(by_time) for pnl in by_time[at]]
    n = len(trades)
    wins = [v for v in trades if v > 0]
    losses = [v for v in trades if v < 0]
    gains, lost = sum(wins, Decimal(0)), -sum(losses, Decimal(0))
    cumulative = peak = max_dd = Decimal(0)
    for pnl in ordered:
        cumulative += pnl
        peak = max(peak, cumulative)
        max_dd = max(max_dd, peak - cumulative)
    longest, current = loss_streaks(ordered)
    # Per-trade streaks are only meaningful when no two events share an exit time.
    exact = all(len(v) == 1 for v in by_time.values())
    trade_longest, trade_current = loss_streaks(trades) if exact else (None, None)
    q = Decimal("0.01")
    return {
        "aggregation_basis": "counts_per_event_drawdown_and_exit_streaks_per_exit_time",
        "exit_times": len(ordered),
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": n - len(wins) - len(losses),
        "net_twd": str(gains - lost),
        "win_rate": len(wins) / n if n else None,
        "expectancy_twd": str(((gains - lost) / n).quantize(q)) if n else None,
        "avg_win_twd": str((gains / len(wins)).quantize(q)) if wins else None,
        "avg_loss_twd": str((-lost / len(losses)).quantize(q)) if losses else None,
        "profit_factor": _finite_float(gains / lost) if lost else None,
        "profit_factor_status": _profit_factor_status(wins, losses, n),
        "max_drawdown_twd": str(max_dd) if n else None,
        "current_drawdown_twd": str(peak - cumulative) if n else None,
        "max_consecutive_losing_exits": longest,
        "current_consecutive_losing_exits": current,
        "max_consecutive_losses": trade_longest,
        "current_consecutive_losses": trade_current,
    }
