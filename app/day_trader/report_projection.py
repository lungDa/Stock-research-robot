"""Strict public shape for an authenticated shadow-replay summary."""
from datetime import datetime
import re

from app.day_trader.atr_exits import STOP_MULTIPLIERS, TARGET_MULTIPLIERS
from app.day_trader.holding_periods import HORIZONS
from app.day_trader.performance import BPS_KEYS

_STRATEGIES = (
    ("next_bar",)
    + tuple(f"fixed_{minutes}m" for minutes in HORIZONS)
    + tuple(f"atr_{kind}_{stop}/{target}" for kind in ("fixed", "trailing")
            for stop in STOP_MULTIPLIERS for target in TARGET_MULTIPLIERS)
)
_SIGNALS = {"BREAKOUT_WATCH", "BREAKDOWN_WATCH", "NO_SIGNAL", "INSUFFICIENT_DATA"}
_COUNTS = ("trades", "wins", "losses", "breakeven")
_COHORT = ("candidate_signals", "missing_strategy", "unmodeled_costs", "matched_signals")
_NUMBERS = ("net_twd", "win_rate", "expectancy_twd_per_trade",
            "profit_factor", "max_realized_drawdown_twd")
_PROFIT_STATES = {"defined", "no_losses", "all_flat", "no_trades"}
_DECIMAL = re.compile(r"-?[0-9]{1,40}(?:\.[0-9]{1,18})?\Z")
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}(?:\.[0-9]{1,6})?[+-][0-9]{2}:[0-9]{2}\Z")


def _count(value):
    return type(value) is int and 0 <= value <= 54


def _project_metrics(row, matched):
    if not isinstance(row, dict):
        return None
    counts = {key: row.get(key) for key in _COUNTS}
    if (not all(_count(value) for value in counts.values()) or counts["trades"] != matched
            or counts["wins"] + counts["losses"] + counts["breakeven"] != matched):
        return None
    state = row.get("profit_factor_status")
    if not isinstance(state, str) or state not in _PROFIT_STATES:
        return None
    if not all(key in row for key in _NUMBERS):
        return None
    values = {key: row[key] for key in _NUMBERS}
    required = {"net_twd"}
    if matched:
        required.update(("win_rate", "expectancy_twd_per_trade", "max_realized_drawdown_twd"))
    if state == "defined":
        required.add("profit_factor")
    for key, value in values.items():
        if key in required:
            if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
                return None
        elif value is not None:
            return None
    return {**counts, **values, "profit_factor_status": state}


def _performance(value):
    if (not isinstance(value, dict) or value.get("scope") != "matched_tick_adjusted_exit_performance"
            or value.get("tradable") is not False or value.get("tax_scenario") != "standard_stock"):
        return None
    cohort = value.get("cohort")
    panels = value.get("by_slippage_bps_per_side")
    if not isinstance(cohort, dict) or not isinstance(panels, dict):
        return None
    coverage = {key: cohort.get(key) for key in _COHORT}
    if not all(_count(count) for count in coverage.values()):
        return None
    matched = coverage["matched_signals"]
    if matched + coverage["missing_strategy"] + coverage["unmodeled_costs"] != coverage["candidate_signals"]:
        return None
    safe = {}
    for bps in BPS_KEYS:
        panel = panels.get(bps)
        if not isinstance(panel, dict):
            return None
        safe[bps] = {}
        for strategy in _STRATEGIES:
            row = _project_metrics(panel.get(strategy), matched)
            if row is None:
                return None
            safe[bps][strategy] = row
    return {
        "scope": "matched_tick_adjusted_exit_performance",
        "tradable": False,
        "tax_scenario": "standard_stock",
        "cohort": coverage,
        "by_slippage_bps_per_side": safe,
    }


def project_shadow_replay(value):
    """Expose only fixed labels, bounded counts, and aggregate cost-adjusted metrics."""
    if (not isinstance(value, dict) or value.get("scope") != "historical_5m_replay"
            or value.get("tradable") is not False):
        return None
    signal = value.get("signal")
    if not isinstance(signal, str) or signal not in _SIGNALS:
        return None
    result = {"scope": "historical_5m_replay", "signal": signal, "tradable": False}
    if signal == "INSUFFICIENT_DATA" and "as_of" not in value:
        return result
    samples, stamp = value.get("samples"), value.get("as_of")
    if not _count(samples) or samples < 21 or not isinstance(stamp, str) or not _TIMESTAMP.fullmatch(stamp):
        return None
    try:
        datetime.fromisoformat(stamp)
    except ValueError:
        return None
    result.update(samples=samples, as_of=stamp)
    performance = _performance(value.get("exit_performance"))
    if performance is not None:
        result["exit_performance"] = performance
    return result
