"""Offline leave-one-stock-out validation for pinned TWSE archives."""
import argparse
import json
from pathlib import Path

from app.day_trader.cross_symbol_walk_forward import cross_symbol_walk_forward
from app.day_trader.walk_forward import (
    DEFAULT_MIN_TRAIN_TRADES, DEFAULT_TEST_SESSIONS, DEFAULT_TRAIN_SESSIONS,
)
from scripts.check_intraday_slippage import ARCHIVE_SHA256
from scripts.check_intraday_walk_forward import load_reference_sessions


def evaluate(inputs, symbols, months, **window):
    if len(symbols) < 2 or len(set(symbols)) != len(symbols) or any(s not in ARCHIVE_SHA256 for s in symbols):
        raise ValueError("choose at least two distinct pinned archive symbols")
    sessions = {}
    references = {}
    for symbol in sorted(symbols):
        key = f"{symbol}.TW"
        sessions[key], references[key] = load_reference_sessions(inputs, symbol, months)
    return {**cross_symbol_walk_forward(sessions, **window), "reference_by_symbol": references}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path, help="directory with SYMBOL.csv and SYMBOL-YYYY-MM.json files")
    parser.add_argument("months", nargs="+", help="consecutive YYYY-MM")
    parser.add_argument("--symbols", nargs="+", choices=sorted(ARCHIVE_SHA256), default=["2002", "2303", "2330"])
    parser.add_argument("--train-sessions", type=int, default=DEFAULT_TRAIN_SESSIONS)
    parser.add_argument("--test-sessions", type=int, default=DEFAULT_TEST_SESSIONS)
    parser.add_argument("--min-train-trades", type=int, default=DEFAULT_MIN_TRAIN_TRADES,
                        help="each: matched trades required in every training peer; pooled: per peer, summed")
    parser.add_argument("--peer-rule", choices=("each", "pooled"), default="each")
    args = parser.parse_args()
    try:
        report = evaluate(args.inputs, args.symbols, args.months, train_sessions=args.train_sessions,
                          test_sessions=args.test_sessions, min_train_trades=args.min_train_trades,
                          peer_rule=args.peer_rule)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
