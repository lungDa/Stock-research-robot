"""Research-only leave-one-stock-out rolling exit validation."""
from decimal import Decimal, ROUND_HALF_UP
import re

from app.day_trader.holding_periods import SHARES
from app.day_trader.walk_forward import (
    BASELINE,
    DEFAULT_MIN_TRAIN_TRADES,
    DEFAULT_TEST_SESSIONS,
    DEFAULT_TRAIN_SESSIONS,
    RANKING_BPS,
    _comparison,
    _daily_strategies,
    _fold_dates,
    _rows_for,
    _validate_windows,
)


def _equal_weight_scores(train):
    """Mean net bps per trade within a stock, then equal weight across stocks."""
    scores = {}
    for strategy in next(iter(train.values())):
        stock_means = []
        for rows_by_strategy in train.values():
            trades = rows_by_strategy[strategy]
            ratios = []
            for row in trades:
                case = row["tick_costs_by_slippage_bps"][RANKING_BPS]
                entry_notional = Decimal(case["buy_price"]) * SHARES
                ratios.append(10000 * Decimal(case["net_twd"]) / entry_notional)
            stock_means.append(sum(ratios) / len(ratios))
        scores[strategy] = sum(stock_means) / len(stock_means)
    return scores


def cross_symbol_walk_forward(sessions_by_symbol, *, train_sessions=DEFAULT_TRAIN_SESSIONS,
                              test_sessions=DEFAULT_TEST_SESSIONS,
                              min_train_trades=DEFAULT_MIN_TRAIN_TRADES):
    """Pick exits on other stocks' prior sessions and test one fully held-out stock."""
    _validate_windows(train_sessions, test_sessions, min_train_trades)
    symbols = sorted(sessions_by_symbol)
    if len(symbols) < 2 or any(not re.fullmatch(r"[0-9]{4,6}[A-Z]?\.(TW|TWO)", s) for s in symbols):
        raise ValueError("provide at least two canonical Taiwan stock symbols")
    date_sets = {symbol: set(sessions_by_symbol[symbol]) for symbol in symbols}
    common = set.intersection(*date_sets.values())
    common_days = sorted(common)
    daily = {symbol: {} for symbol in symbols}
    cohorts = {symbol: {} for symbol in symbols}
    for symbol in symbols:
        for day in common_days:
            cohorts[symbol][day], daily[symbol][day] = _daily_strategies(
                symbol, day, sessions_by_symbol[symbol][day]
            )

    folds = []
    pooled = {symbol: ([], []) for symbol in symbols}
    for train_days, test_days in _fold_dates(common_days, train_sessions, test_sessions):
        train = {
            symbol: {strategy: _rows_for(train_days, daily[symbol], strategy)
                     for strategy in daily[symbol][train_days[0]]}
            for symbol in symbols
        }
        results = {}
        for holdout in symbols:
            sources = {symbol: rows for symbol, rows in train.items() if symbol != holdout}
            counts = {symbol: len(rows[BASELINE]) for symbol, rows in sources.items()}
            shortages = [symbol for symbol, n in counts.items() if n < min_train_trades]
            result = {
                "train_trades_by_symbol": counts,
                "below_minimum_train_symbols": shortages,
                "test_matched_trades": sum(cohorts[holdout][day]["matched_signals"] for day in test_days),
                "selected_strategy": None,
            }
            if shortages:
                result["status"] = "insufficient_peer_training_trades"
            else:
                scores = _equal_weight_scores(sources)
                chosen = min(scores, key=lambda name: (-scores[name], name != BASELINE, name))
                result["selected_strategy"] = chosen
                result["peer_training_score_bps"] = format(
                    scores[chosen].quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP), "f"
                )
                test = _rows_for(test_days, daily[holdout], chosen)
                baseline = _rows_for(test_days, daily[holdout], BASELINE)
                result["status"] = "evaluated" if test else "no_matched_test_trades"
                result["comparison"] = _comparison(test, baseline)
                pooled[holdout][0].extend(test)
                pooled[holdout][1].extend(baseline)
            results[holdout] = result
        folds.append({
            "train_dates_taipei": [day.isoformat() for day in train_days],
            "test_dates_taipei": [day.isoformat() for day in test_days],
            "held_out_results": results,
        })

    first_tail = min(len(common_days), train_sessions + test_sessions * len(folds))
    return {
        "scope": "historical_cross_symbol_walk_forward",
        "tradable": False,
        "symbols": symbols,
        "baseline": BASELINE,
        "ranking_slippage_bps_per_side": int(RANKING_BPS),
        "ranking_method": "equal_weight_peer_mean_net_bps",
        "train_sessions": train_sessions,
        "test_sessions": test_sessions,
        "min_train_trades_per_peer": min_train_trades,
        "common_dates_taipei": [day.isoformat() for day in common_days],
        "coverage_by_symbol": {
            symbol: {
                "accepted_sessions": len(date_sets[symbol]),
                "excluded_noncommon_dates_taipei": [
                    day.isoformat() for day in sorted(date_sets[symbol] - common)
                ],
            } for symbol in symbols
        },
        "unused_trailing_dates_taipei": [day.isoformat() for day in common_days[first_tail:]],
        "folds": folds,
        "pooled_out_of_sample_by_symbol": {
            symbol: _comparison(*pooled[symbol]) for symbol in symbols
        },
    }
