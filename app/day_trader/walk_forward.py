"""Research-only, chronological walk-forward comparison on validated sessions."""
from datetime import date, datetime, time
from decimal import Decimal

from app.day_trader.atr_exits import compare_atr_exit_modes
from app.day_trader.holding_periods import compare_holding_periods
from app.day_trader.performance import BPS_KEYS, matched_exit_rows, metrics_for_rows
from app.day_trader.replay import breakout_outcomes
from app.services.freshness import TAIPEI

BASELINE = "fixed_60m"
RANKING_BPS = "10"
DEFAULT_TRAIN_SESSIONS = 20
DEFAULT_TEST_SESSIONS = 5
DEFAULT_MIN_TRAIN_TRADES = 5


def _metrics(rows):
    return {bps: metrics_for_rows(rows, bps) for bps in BPS_KEYS}


def _comparison(selected, baseline):
    model = _metrics(selected)
    control = _metrics(baseline)
    return {
        "selected": model,
        "baseline": control,
        "net_delta_twd_by_slippage_bps": {
            bps: format(Decimal(model[bps]["net_twd"]) - Decimal(control[bps]["net_twd"]), "f")
            if model[bps]["trades"] else None for bps in BPS_KEYS
        },
    }


def _daily_strategies(symbol, day, bars):
    if not isinstance(day, date) or isinstance(day, datetime) or not 21 <= len(bars) <= 54:
        raise ValueError("expected one Taiwan trading date with 21–54 completed bars")
    for bar in bars:
        stamp = bar.timestamp
        if stamp.utcoffset() is None:
            raise ValueError("session bars must be timezone-aware")
        local = stamp.astimezone(TAIPEI)
        if (local.date() != day or not time(9, 5) <= local.time() <= time(13, 30)
                or local.minute % 5 or local.second or local.microsecond):
            raise ValueError("bar is outside its Taiwan trading session")
    holding = compare_holding_periods(symbol, bars)  # Also validates continuity and data.
    fixed, trailing = compare_atr_exit_modes(symbol, bars)
    return matched_exit_rows(breakout_outcomes(symbol, bars), holding, fixed, trailing)


def _choose(train_rows, min_train_trades):
    # Every candidate is scored on exactly the same training signals.
    if len(train_rows[BASELINE]) < min_train_trades:
        return None
    def score(name):
        net = sum(Decimal(row["tick_costs_by_slippage_bps"][RANKING_BPS]["net_twd"])
                  for row in train_rows[name])
        return -net, name != BASELINE, name
    return min(train_rows, key=score)


def _rows_for(days, daily, strategy):
    return [row for day in days for row in daily[day][strategy]]


def _validate_windows(train_sessions, test_sessions, min_train_trades):
    for size in (train_sessions, test_sessions, min_train_trades):
        if type(size) is not int or size < 1:
            raise ValueError("window sizes and training trade minimum must be positive integers")


def _fold_dates(days, train_sessions, test_sessions):
    for start in range(train_sessions, len(days) - test_sessions + 1, test_sessions):
        yield days[start - train_sessions:start], days[start:start + test_sessions]


def walk_forward(symbol, sessions, *, train_sessions=DEFAULT_TRAIN_SESSIONS,
                 test_sessions=DEFAULT_TEST_SESSIONS, min_train_trades=DEFAULT_MIN_TRAIN_TRADES):
    """Rank prior sessions only; lock one strategy per disjoint test fold.

    The caller supplies date-keyed ordinary-stock sessions that have already
    passed provenance checks. A session never spans train and test windows.
    """
    _validate_windows(train_sessions, test_sessions, min_train_trades)
    days = sorted(sessions)
    cached = {}
    daily_cohorts = {}
    for day in days:
        daily_cohorts[day], cached[day] = _daily_strategies(symbol, day, sessions[day])
    folds = []
    pooled_model, pooled_baseline = [], []
    for train_days, test_days in _fold_dates(days, train_sessions, test_sessions):
        train = {strategy: _rows_for(train_days, cached, strategy) for strategy in cached[train_days[0]]}
        chosen = _choose(train, min_train_trades)
        fold = {
            "train_dates_taipei": [d.isoformat() for d in train_days],
            "test_dates_taipei": [d.isoformat() for d in test_days],
            "train_trades": len(train[BASELINE]),
            "test_matched_trades": sum(daily_cohorts[d]["matched_signals"] for d in test_days),
            "selected_strategy": chosen,
        }
        if chosen is None:
            fold["status"] = "insufficient_training_trades"
        else:
            selected = _rows_for(test_days, cached, chosen)
            baseline = _rows_for(test_days, cached, BASELINE)
            fold["status"] = "evaluated" if selected else "no_matched_test_trades"
            fold["comparison"] = _comparison(selected, baseline)
            pooled_model.extend(selected)
            pooled_baseline.extend(baseline)
        folds.append(fold)
    first_tail = min(len(days), train_sessions + test_sessions * len(folds))
    return {
        "scope": "historical_walk_forward",
        "tradable": False,
        "symbol": symbol,
        "baseline": BASELINE,
        "ranking_slippage_bps_per_side": int(RANKING_BPS),
        "train_sessions": train_sessions,
        "test_sessions": test_sessions,
        "min_train_trades": min_train_trades,
        "accepted_sessions": len(days),
        "unused_trailing_dates_taipei": [d.isoformat() for d in days[first_tail:]],
        "cohort_totals": {key: sum(c[key] for c in daily_cohorts.values()) for key in
                          ("candidate_signals", "missing_strategy", "unmodeled_costs", "matched_signals")},
        "folds": folds,
        "pooled_out_of_sample": _comparison(pooled_model, pooled_baseline),
    }
