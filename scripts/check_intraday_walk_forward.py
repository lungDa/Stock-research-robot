"""Run the offline walk-forward research on a pinned archive and ordered TWSE months."""
import argparse
import json
from datetime import date
import re
from pathlib import Path

from app.day_trader.walk_forward import (
    DEFAULT_MIN_TRAIN_TRADES,
    DEFAULT_TEST_SESSIONS,
    DEFAULT_TRAIN_SESSIONS,
    walk_forward,
)
from scripts.check_intraday_slippage import ARCHIVE_SHA256, validated_sessions


def load_reference_sessions(inputs, symbol, months):
    """Load consecutive, individually checked TWSE reference months."""
    if not months or any(not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", m) for m in months):
        raise ValueError("provide reference months in YYYY-MM format")
    firsts = [date.fromisoformat(m + "-01") for m in months]
    offsets = [d.year * 12 + d.month for d in firsts]
    if any(next_ != current + 1 for current, next_ in zip(offsets, offsets[1:])):
        raise ValueError("provide consecutive ascending reference months")
    sessions = {}
    rejected = {}
    reference_count = 0
    for month in months:
        accepted, invalid, count = validated_sessions(
            inputs / f"{symbol}.csv", inputs / f"{symbol}-{month}.json", month, symbol
        )
        sessions.update(accepted)
        rejected.update(invalid)
        reference_count += count
    return sessions, {
        "reference_months": list(months),
        "reference_sessions": reference_count,
        "rejected_sessions": rejected,
    }


def evaluate(inputs, symbol, months, **window):
    sessions, coverage = load_reference_sessions(inputs, symbol, months)
    return {**walk_forward(f"{symbol}.TW", sessions, **window), **coverage}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path, help="directory containing SYMBOL.csv and SYMBOL-YYYY-MM.json")
    parser.add_argument("symbol", choices=sorted(ARCHIVE_SHA256))
    parser.add_argument("months", nargs="+")
    parser.add_argument("--train-sessions", type=int, default=DEFAULT_TRAIN_SESSIONS)
    parser.add_argument("--test-sessions", type=int, default=DEFAULT_TEST_SESSIONS)
    parser.add_argument("--min-train-trades", type=int, default=DEFAULT_MIN_TRAIN_TRADES)
    args = parser.parse_args()
    print(json.dumps(evaluate(args.inputs, args.symbol, args.months, train_sessions=args.train_sessions,
                              test_sessions=args.test_sessions, min_train_trades=args.min_train_trades),
                     ensure_ascii=False, indent=2, allow_nan=False))
