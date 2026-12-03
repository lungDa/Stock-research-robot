"""Comparable, cost-adjusted statistics for research-only Day Trader exits."""
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

from app.day_trader.tick_costs import SLIPPAGE_BPS

BPS_KEYS = tuple(map(str, SLIPPAGE_BPS))
METRIC_PRECISION = Decimal("0.000001")


def _utc(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("performance timestamps must be timezone-aware")
    return stamp.astimezone(timezone.utc)


def _index(rows):
    indexed = {}
    for row in rows:
        signal = _utc(row["signal_end"])
        if signal in indexed:
            raise ValueError("duplicate signal in strategy")
        indexed[signal] = row
    return indexed


def _is_modeled(row):
    cases = row.get("tick_costs_by_slippage_bps", {})
    return all(cases.get(key, {}).get("status") == "modeled" for key in BPS_KEYS)


def _rounded(value):
    return format(value.quantize(METRIC_PRECISION, rounding=ROUND_HALF_UP), "f")


def metrics_for_rows(rows, bps):
    """Summarize already matched, modeled round trips at standard stock tax."""
    by_exit = defaultdict(Decimal)
    gains = losses = Decimal(0)
    wins = losing = flat = 0
    for row in rows:
        pnl = Decimal(row["tick_costs_by_slippage_bps"][bps]["net_twd"])
        exit_at = _utc(row["exit_end"])
        by_exit[exit_at] += pnl
        if pnl > 0:
            wins += 1
            gains += pnl
        elif pnl < 0:
            losing += 1
            losses -= pnl
        else:
            flat += 1

    cumulative = peak = drawdown = Decimal(0)
    for exit_at in sorted(by_exit):
        cumulative += by_exit[exit_at]
        peak = max(peak, cumulative)
        drawdown = max(drawdown, peak - cumulative)

    n = wins + losing + flat
    net = gains - losses
    if losses:
        profit_status = "defined"
    elif wins:
        profit_status = "no_losses"
    elif n:
        profit_status = "all_flat"
    else:
        profit_status = "no_trades"
    return {
        "trades": n,
        "wins": wins,
        "losses": losing,
        "breakeven": flat,
        "net_twd": format(net, "f"),
        "win_rate": _rounded(Decimal(wins) / n) if n else None,
        "expectancy_twd_per_trade": _rounded(net / n) if n else None,
        "profit_factor": _rounded(gains / losses) if losses else None,
        "profit_factor_status": profit_status,
        "max_realized_drawdown_twd": format(drawdown, "f") if n else None,
    }


def matched_exit_rows(next_bar, holding, fixed_atr, trailing_atr):
    """Return the common modeled cohort and its per-strategy round trips."""
    strategy_rows = {"next_bar": next_bar["trades"]}
    strategy_rows.update({f"fixed_{minutes}m": rows for minutes, rows in holding["horizons"].items()})
    strategy_rows.update({f"atr_fixed_{key}": rows for key, rows in fixed_atr["variants"].items()})
    strategy_rows.update({f"atr_trailing_{key}": rows for key, rows in trailing_atr["variants"].items()})
    index = {strategy: _index(rows) for strategy, rows in strategy_rows.items()}
    candidate_sets = [set(rows) for rows in index.values()]
    candidates = set.union(*candidate_sets)
    shared = set.intersection(*candidate_sets)
    matched = sorted(at for at in shared if all(_is_modeled(rows[at]) for rows in index.values()))
    matched_rows = {strategy: [rows[at] for at in matched] for strategy, rows in index.items()}
    cohort = {
        "candidate_signals": len(candidates),
        "missing_strategy": len(candidates) - len(shared),
        "unmodeled_costs": len(shared) - len(matched),
        "matched_signals": len(matched),
        "signal_ends_utc": [at.isoformat() for at in matched],
    }
    return cohort, matched_rows


def summarize_exit_performance(next_bar, holding, fixed_atr, trailing_atr):
    """Compare every exit and slip scenario on the same modeled cohort.

    Group same-time exits before measuring realized P&L drawdown. Historical
    trades may overlap, so this is not a capital-constrained portfolio curve.
    """
    cohort, matched_rows = matched_exit_rows(next_bar, holding, fixed_atr, trailing_atr)
    return {
        "scope": "matched_tick_adjusted_exit_performance",
        "tradable": False,
        "tax_scenario": "standard_stock",
        "cohort": cohort,
        "by_slippage_bps_per_side": {
            bps: {strategy: metrics_for_rows(rows, bps) for strategy, rows in matched_rows.items()}
            for bps in BPS_KEYS
        },
    }
