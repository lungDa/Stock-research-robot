"""Research-only leave-one-stock-out rolling exit validation."""
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import re

from app.day_trader.holding_periods import SHARES, WINDOW_BARS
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


def _trade_bps(row):
    case = row["tick_costs_by_slippage_bps"][RANKING_BPS]
    return 10000 * Decimal(case["net_twd"]) / (Decimal(case["buy_price"]) * SHARES)


def _pooled_scores(train):
    """v2: mean net bps over every peer training trade (each trade weighted
    equally); a peer with no trades contributes none."""
    scores = {}
    for strategy in next(iter(train.values())):
        ratios = [_trade_bps(row) for rows_by_strategy in train.values() for row in rows_by_strategy[strategy]]
        scores[strategy] = sum(ratios) / len(ratios)
    return scores


PEER_RULES = ("each", "pooled")


def minimum_bar_volume(max_participation_bps):
    if max_participation_bps is None:
        return None
    if type(max_participation_bps) is not int or not 1 <= max_participation_bps <= 10000:
        raise ValueError("max_participation_bps must be 1 to 10000 (or omitted)")
    return (SHARES * 10000 + max_participation_bps - 1) // max_participation_bps


def _apply_volume_stress(cohort, rows, bars, min_volume):
    """Filter the same completed 60m window for all variants before ranking."""
    index = {bar.timestamp: i for i, bar in enumerate(bars)}
    kept = set()
    for iso in cohort["signal_ends_utc"]:
        ts = datetime.fromisoformat(iso)
        start = index[ts] + 1
        window = bars[start:start + WINDOW_BARS]
        if len(window) == WINDOW_BARS and all(bar.volume >= min_volume for bar in window):
            kept.add(ts)
    excluded = cohort["matched_signals"] - len(kept)
    return (
        {**cohort, "matched_signals": len(kept), "excluded_volume_stress": excluded},
        {name: [row for row in trades if datetime.fromisoformat(row["signal_end"]) in kept]
         for name, trades in rows.items()},
    )


def cross_symbol_walk_forward(sessions_by_symbol, *, train_sessions=DEFAULT_TRAIN_SESSIONS,
                              test_sessions=DEFAULT_TEST_SESSIONS,
                              min_train_trades=DEFAULT_MIN_TRAIN_TRADES, max_participation_bps=None,
                              peer_rule="each"):
    """Pick exits on other stocks' prior sessions and test one fully held-out stock.

    peer_rule "each" (v1): every peer needs min_train_trades baseline trades;
    stock-equal ranking. "pooled" (v2, pre-registered 2026-12-21): the peers'
    trades summed need min_train_trades x number of peers; trade-weighted
    ranking. The test gate is the caller's and is the same for both."""
    if peer_rule not in PEER_RULES:
        raise ValueError("peer_rule must be 'each' or 'pooled'")
    min_volume = minimum_bar_volume(max_participation_bps)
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
            bars = sessions_by_symbol[symbol][day]
            cohort, rows = _daily_strategies(symbol, day, bars)
            if min_volume is not None:
                cohort, rows = _apply_volume_stress(cohort, rows, bars, min_volume)
            cohorts[symbol][day], daily[symbol][day] = cohort, rows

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
            result = {
                "train_trades_by_symbol": counts,
                "test_matched_trades": sum(cohorts[holdout][day]["matched_signals"] for day in test_days),
                "selected_strategy": None,
            }
            if peer_rule == "each":
                shortages = [symbol for symbol, n in counts.items() if n < min_train_trades]
                result["below_minimum_train_symbols"] = shortages
                insufficient = bool(shortages)
            else:
                # Denominator: every named peer, including ones with no trades.
                total = sum(counts.values())
                result.update(total_peer_train_trades=total,
                              active_peer_count=sum(1 for n in counts.values() if n),
                              largest_peer_trade_share=(format((Decimal(max(counts.values())) / total).quantize(
                                  Decimal("0.0001"), rounding=ROUND_HALF_UP), "f") if total else None))
                insufficient = total < min_train_trades * len(counts)
            if insufficient:
                result["status"] = "insufficient_peer_training_trades"
            else:
                scores = (_equal_weight_scores if peer_rule == "each" else _pooled_scores)(sources)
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
    volume_stress = {} if min_volume is None else {"volume_stress": {
        "max_participation_bps": max_participation_bps,
        "minimum_reported_volume_per_bar": min_volume,
        "excluded_matched_signals_by_symbol": {
            symbol: sum(cohorts[symbol][day]["excluded_volume_stress"] for day in common_days)
            for symbol in symbols
        },
    }}
    return {
        "scope": "historical_cross_symbol_walk_forward",
        **volume_stress,
        "tradable": False,
        "symbols": symbols,
        "baseline": BASELINE,
        "ranking_slippage_bps_per_side": int(RANKING_BPS),
        **({"ranking_method": "equal_weight_peer_mean_net_bps", "min_train_trades_per_peer": min_train_trades}
           if peer_rule == "each" else
           {"peer_rule": "pooled", "ranking_method": "pooled_mean_net_bps",
            "min_total_peer_train_trades": min_train_trades * (len(symbols) - 1)}),
        "train_sessions": train_sessions,
        "test_sessions": test_sessions,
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
