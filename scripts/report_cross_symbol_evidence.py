"""Offline cross-stock report gate: frozen inputs, provenance, and coverage."""
import argparse
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from app.day_trader.cross_symbol_walk_forward import PEER_RULES, minimum_bar_volume
from app.day_trader.walk_forward import (
    DEFAULT_MIN_TRAIN_TRADES, DEFAULT_TEST_SESSIONS, DEFAULT_TRAIN_SESSIONS,
)
from scripts.check_cross_symbol_walk_forward import evaluate
from scripts.prepare_twse_replay_inputs import ARCHIVE_SHA256, _month, preflight
from scripts.verify_twse_raw_references import verify_raw_references

DEFAULT_MIN_TEST_FOLDS = 3
DEFAULT_MIN_TEST_TRADES = 20
MAX_INPUT_BYTES = 32 * 1024 * 1024
EXIT_CODES = {
    "descriptive_report_ready": 0,
    "input_blocked": 2,
    "insufficient_oos_coverage": 3,
    "evaluation_blocked": 4,
}


# The registered v2 run (docs/DAY_TRADER_INTEGRATION.md, 2026-12-21): with the
# same inputs every fold v1 maximal evaluated is evaluated by v2 too, so its
# matched trades cannot fall below v1 maximal's. A drop is a data or code
# error, reported as evaluation_blocked rather than read as a result.
V2_REGISTERED = {"symbols": ["2002", "2303", "2330"],
                 "months": [f"{y}-{m:02d}" for y, m in
                            [(2024, m) for m in range(2, 13)] + [(2025, m) for m in range(1, 13)]
                            + [(2026, m) for m in range(1, 4)]]}
V1_MAXIMAL_TRADES = {"2002.TW": 13, "2303.TW": 16, "2330.TW": 19}


def _peer_training_by_fold(out):
    """v2 diagnostics without performance: per fold and held-out stock."""
    keep = ("status", "train_trades_by_symbol", "total_peer_train_trades",
            "active_peer_count", "largest_peer_trade_share", "test_matched_trades")
    return [{"test_dates_taipei": fold["test_dates_taipei"],
             "held_out": {symbol: {k: row[k] for k in keep if k in row}
                          for symbol, row in fold["held_out_results"].items()}}
            for fold in out["folds"]]


def _validate_request(symbols, months, limits):
    if len(symbols) < 2 or len(set(symbols)) != len(symbols) or any(s not in ARCHIVE_SHA256 for s in symbols):
        raise ValueError("choose at least two distinct pinned archive symbols")
    if not months:
        raise ValueError("choose consecutive reference months")
    dates = [_month(month) for month in months]
    ordinals = [day.year * 12 + day.month for day in dates]
    if any(right != left + 1 for left, right in zip(ordinals, ordinals[1:])):
        raise ValueError("choose consecutive ascending reference months")
    if any(type(v) is not int or v < 1 for v in limits.values()):
        raise ValueError("all window sizes and sample gates must be positive integers")


def _input_names(symbols, months):
    for symbol in symbols:
        yield f"{symbol}.csv"
        for month in months:
            yield f"{symbol}-{month}.json"
            yield f"{symbol}-{month}.provenance.json"


def _copy_hash(source, target):
    if source.is_symlink() or not source.is_file():
        raise ValueError("expected a regular local input file")
    digest = hashlib.sha256()
    total = 0
    with source.open("rb") as inp, target.open("xb") as out:
        while chunk := inp.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_INPUT_BYTES:
                raise ValueError("input file exceeds 32 MiB")
            digest.update(chunk)
            out.write(chunk)
    return digest.hexdigest()


def _freeze(inputs, target, symbols, months):
    hashes, problems = {}, []
    for name in _input_names(symbols, months):
        source = inputs / name
        dest = target / name
        # Let preflight group absent files with their related stock/month.
        if not source.exists() and not source.is_symlink():
            continue
        try:
            hashes[name] = _copy_hash(source, dest)
        except (OSError, ValueError):
            dest.unlink(missing_ok=True)
            problems.append({"file": name, "issue": "input_snapshot_rejected"})
    return hashes, problems


def _reference_requests(precheck, symbols, months):
    needed = {row.get("file") for row in precheck["blockers"]}
    requests = []
    for symbol in symbols:
        for month in months:
            stem = f"{symbol}-{month}"
            if f"{stem}.json" not in needed and f"{stem}.provenance.json" not in needed:
                continue
            query = urlencode({"date": month.replace("-", "") + "01", "response": "html", "stockNo": symbol})
            requests.append({"symbol": symbol, "month": month, "expected_reference": f"{stem}.json",
                             "twse_request_url": "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?" + query})
    return requests


def _test_coverage(result):
    summaries = {}
    for symbol in result["symbols"]:
        held = [fold["held_out_results"][symbol] for fold in result["folds"]]
        completed = [fold for fold in held if fold["status"] == "evaluated"]
        trades = sum(fold["test_matched_trades"] for fold in completed)
        pooled = result["pooled_out_of_sample_by_symbol"][symbol]
        for variant in ("selected", "baseline"):
            if any(row["trades"] != trades for row in pooled[variant].values()):
                raise ValueError("test cohort mismatch")
        summaries[symbol] = {
            "evaluated_folds": len(completed),
            "abstained_folds": sum(fold["status"] == "insufficient_peer_training_trades" for fold in held),
            "folds_without_matched_trades": sum(fold["status"] == "no_matched_test_trades" for fold in held),
            "matched_test_trades": trades,
            # Descriptive ceiling only (never used by the gate): matched
            # signals on every test day, including folds that abstained
            # because a peer had too few training trades.
            "matched_test_trades_upper_bound": sum(fold["test_matched_trades"] for fold in held),
        }
        if result.get("peer_rule") == "pooled":
            # v2 diagnostics only: how concentrated the peers' training was.
            summaries[symbol]["evaluated_folds_single_active_peer"] = sum(
                1 for fold in completed if fold.get("active_peer_count") == 1)
    return summaries


def report(inputs, symbols, months, *, train_sessions=DEFAULT_TRAIN_SESSIONS,
           test_sessions=DEFAULT_TEST_SESSIONS, min_train_trades=DEFAULT_MIN_TRAIN_TRADES,
           min_test_folds=DEFAULT_MIN_TEST_FOLDS, min_test_trades=DEFAULT_MIN_TEST_TRADES,
           raw_manifest=None, max_participation_bps=None, peer_rule="each"):
    if peer_rule not in PEER_RULES:
        raise ValueError("peer_rule must be 'each' or 'pooled'")
    limits = {"train_sessions": train_sessions, "test_sessions": test_sessions,
              "min_train_trades": min_train_trades, "min_test_folds": min_test_folds,
              "min_test_trades": min_test_trades}
    _validate_request(symbols, months, limits)
    symbols = sorted(symbols)
    minimum_bar_volume(max_participation_bps)
    stress_args = {} if max_participation_bps is None else {"max_participation_bps": max_participation_bps}
    # v1 ("each") keeps its recipe and evidence ID unchanged.
    peer_args = {} if peer_rule == "each" else {"peer_rule": peer_rule}
    recipe = {"symbols": symbols, "months": list(months), **limits, **stress_args, **peer_args}
    with TemporaryDirectory(prefix="cross-symbol-evidence-") as work:
        frozen = Path(work)
        hashes, snapshot_errors = _freeze(inputs, frozen, symbols, months)
        evidence = {"schema_version": 1, "recipe": recipe, "sha256_by_file": hashes}
        raw_audit = None
        if raw_manifest is not None:
            raw_audit = verify_raw_references(raw_manifest, frozen, symbols, months)
            evidence["raw_inputs"] = {
                "manifest_sha256": raw_audit["manifest_sha256"],
                "sha256_by_reference": {stem: row["sha256"] for stem, row in raw_audit["references"].items()},
            }
            snapshot_errors.extend(raw_audit["blockers"])
        evidence_id = hashlib.sha256(json.dumps(evidence, sort_keys=True,
                                                separators=(",", ":")).encode()).hexdigest()
        checked = preflight(frozen, symbols, months, min_common_sessions=train_sessions + test_sessions,
                            require_provenance=True)
        if snapshot_errors:
            checked["blockers"].extend(snapshot_errors)
            checked["ready_for_replay"] = False
        result = {"scope": "cross_symbol_evidence_report", "tradable": False,
                  "evidence": {**evidence, "id": evidence_id}, "preflight": checked}
        if raw_audit is not None:
            result["raw_reference_audit"] = raw_audit
        if not checked["ready_for_replay"]:
            return {**result, "status": "input_blocked",
                    "reference_requests": _reference_requests(checked, symbols, months)}
        try:
            out = evaluate(frozen, symbols, months, train_sessions=train_sessions,
                           test_sessions=test_sessions, min_train_trades=min_train_trades,
                           **stress_args, **peer_args)
            expected_ranking = "equal_weight_peer_mean_net_bps" if peer_rule == "each" else "pooled_mean_net_bps"
            if out["ranking_method"] != expected_ranking:
                raise ValueError("evaluator used a different peer rule")
            if (out["tradable"] is not False or out["symbols"] != [f"{symbol}.TW" for symbol in symbols]
                    or out["common_dates_taipei"] != checked["common_dates_taipei"]):
                raise ValueError("preflight and evaluator disagree on research scope or common dates")
            summaries = _test_coverage(out)
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
            return {**result, "status": "evaluation_blocked", "reason": "inconsistent_or_unusable_replay_result"}

    if peer_rule == "pooled":
        result["peer_training_by_fold"] = _peer_training_by_fold(out)
        defaults = (train_sessions, test_sessions, min_train_trades, min_test_folds, min_test_trades) == (
            DEFAULT_TRAIN_SESSIONS, DEFAULT_TEST_SESSIONS, DEFAULT_MIN_TRAIN_TRADES,
            DEFAULT_MIN_TEST_FOLDS, DEFAULT_MIN_TEST_TRADES)
        if (defaults and not stress_args and symbols == V2_REGISTERED["symbols"]
                and list(months) == V2_REGISTERED["months"]):
            below = {symbol: summaries[symbol]["matched_test_trades"] for symbol, floor in V1_MAXIMAL_TRADES.items()
                     if summaries[symbol]["matched_test_trades"] < floor}
            if below:
                return {**result, "test_coverage_by_symbol": summaries, "status": "evaluation_blocked",
                        "reason": "below_v1_maximal_trades", "below_v1_maximal_trades": below}
    shortages = {
        symbol: [field for field, required in (("evaluated_folds", min_test_folds),
                                               ("matched_test_trades", min_test_trades))
                 if counts[field] < required]
        for symbol, counts in summaries.items()
    }
    shortages = {symbol: fields for symbol, fields in shortages.items() if fields}
    result["test_coverage_by_symbol"] = summaries
    if stress_args:
        result["volume_stress"] = out["volume_stress"]
    if shortages:
        return {**result, "status": "insufficient_oos_coverage", "below_reporting_threshold": shortages}
    return {**result, "status": "descriptive_report_ready", "out_of_sample": out}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("--symbols", nargs="+", choices=sorted(ARCHIVE_SHA256), required=True)
    parser.add_argument("--months", nargs="+", required=True)
    parser.add_argument("--train-sessions", type=int, default=DEFAULT_TRAIN_SESSIONS)
    parser.add_argument("--test-sessions", type=int, default=DEFAULT_TEST_SESSIONS)
    parser.add_argument("--min-train-trades", type=int, default=DEFAULT_MIN_TRAIN_TRADES)
    parser.add_argument("--min-test-folds", type=int, default=DEFAULT_MIN_TEST_FOLDS)
    parser.add_argument("--min-test-trades", type=int, default=DEFAULT_MIN_TEST_TRADES)
    parser.add_argument("--max-participation-bps", type=int,
                        help="optional 1–10000 bps cap per reported volume bar in the common 60m window")
    parser.add_argument("--raw-manifest", type=Path, help="require and verify originals for every stock/month")
    parser.add_argument("--peer-rule", choices=PEER_RULES, default="each",
                        help="each (v1): every peer needs --min-train-trades; pooled (v2): the peers' sum "
                             "needs --min-train-trades x number of peers")
    args = parser.parse_args(argv)
    try:
        result = report(args.inputs, args.symbols, args.months, train_sessions=args.train_sessions,
                        test_sessions=args.test_sessions, min_train_trades=args.min_train_trades,
                        min_test_folds=args.min_test_folds, min_test_trades=args.min_test_trades,
                        raw_manifest=args.raw_manifest, max_participation_bps=args.max_participation_bps,
                        peer_rule=args.peer_rule)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return EXIT_CODES[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
