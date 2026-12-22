"""Re-run guarded evidence with a staged repair without modifying active inputs."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts import report_cross_symbol_evidence as gate
from scripts.plan_twse_backfill import requested_pairs
from scripts.prepare_twse_replay_inputs import MAX_BATCH_REPORTS, import_batch, parse_batch_manifest
from scripts.verify_twse_raw_references import _bounded_file

LIMIT_NAMES = ("train_sessions", "test_sessions", "min_train_trades", "min_test_folds", "min_test_trades")


def _review_plan(previous):
    repairs = set(requested_pairs(previous))
    if not repairs:
        raise ValueError("the previous report contains no reference requests")
    evidence = previous.get("evidence")
    if not isinstance(evidence, dict) or not isinstance(evidence.get("recipe"), dict):
        raise ValueError("the previous report has no evidence recipe")
    recipe = evidence["recipe"]
    required = {"symbols", "months", *LIMIT_NAMES}
    if not required <= recipe.keys() or recipe.keys() - required - {"max_participation_bps", "peer_rule"}:
        raise ValueError("unexpected evidence recipe fields")
    symbols, months = recipe["symbols"], recipe["months"]
    if any(not isinstance(v, list) or any(not isinstance(x, str) for x in v) for v in (symbols, months)):
        raise ValueError("invalid evidence stock/month scope")
    if len(symbols) * len(months) > MAX_BATCH_REPORTS:
        raise ValueError("the complete original manifest exceeds the batch limit")
    limits = {name: recipe[name] for name in LIMIT_NAMES}
    gate._validate_request(symbols, months, limits)
    if "max_participation_bps" in recipe:
        if recipe["max_participation_bps"] is None:
            raise ValueError("invalid volume stress setting")
        gate.minimum_bar_volume(recipe["max_participation_bps"])
        limits["max_participation_bps"] = recipe["max_participation_bps"]
    if "peer_rule" in recipe:
        # Only v2 records it; keep it so the repaired run has the same recipe.
        if recipe["peer_rule"] != "pooled":
            raise ValueError("invalid peer rule")
        limits["peer_rule"] = recipe["peer_rule"]
    scope = {(symbol, month) for symbol in symbols for month in months}
    if not repairs <= scope:
        raise ValueError("repair requests fall outside the evidence scope")
    if not isinstance(evidence.get("sha256_by_file"), dict) or not isinstance(evidence.get("id"), str):
        raise ValueError("the previous report has no input fingerprints")
    return symbols, months, limits, repairs, scope - repairs, evidence


def _read_manifest(path, scope, label):
    entries = parse_batch_manifest(_bounded_file(path)) if path is not None else []
    keys = {(entry["symbol"], entry["period"]) for entry in entries}
    if keys != scope:
        raise ValueError(f"{label} manifest does not match the expected stock/month scope")
    return entries


def _copy_originals(entries, source_manifest, originals):
    result = []
    for entry in sorted(entries, key=lambda row: (row["symbol"], row["period"])):
        name = f'{entry["symbol"]}-{entry["period"]}-original'
        data = _bounded_file(source_manifest.parent / entry["file"])
        with (originals / name).open("xb") as out:
            out.write(data)
        result.append({**entry, "file": name})
    return result


def _save_manifest(path, entries):
    path.write_text(json.dumps(entries, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")


def verify_backfill(previous, active, bundle, *, existing_originals=None):
    """Freeze the original scope, re-import repaired bytes, and reuse its exact settings."""
    symbols, months, limits, repairs, existing, evidence = _review_plan(previous)
    for path in (bundle, bundle / "originals", bundle / "references"):
        if path.is_symlink() or not path.is_dir():
            raise ValueError("expected a local staged bundle with originals and references")
    stage_manifest = bundle / "originals" / "batch.json"
    stage_entries = _read_manifest(stage_manifest, repairs, "staged")
    base_entries = _read_manifest(existing_originals, existing, "existing")
    with TemporaryDirectory(prefix="twse-backfill-replay-") as tmp:
        work = Path(tmp)
        frozen, originals = work / "inputs", work / "originals"
        frozen.mkdir()
        originals.mkdir()
        hashes, failures = gate._freeze(active, frozen, symbols, months)
        if failures or hashes != evidence["sha256_by_file"]:
            raise ValueError("active inputs changed since the blocked evidence report; generate a fresh report")
        new_entries = _copy_originals(stage_entries, stage_manifest, originals)
        old_entries = _copy_originals(base_entries, existing_originals, originals)
        repair_manifest = originals / "repairs.json"
        strict_manifest = originals / "batch.json"
        _save_manifest(repair_manifest, new_entries)
        _save_manifest(strict_manifest, sorted(new_entries + old_entries, key=lambda e: (e["symbol"], e["period"])))

        for symbol, month in repairs:
            for suffix in (".json", ".provenance.json"):
                (frozen / f"{symbol}-{month}{suffix}").unlink(missing_ok=True)
        import_batch(repair_manifest, frozen)
        for symbol, month in sorted(repairs):
            for suffix in (".json", ".provenance.json"):
                name = f"{symbol}-{month}{suffix}"
                if _bounded_file(frozen / name) != _bounded_file(bundle / "references" / name):
                    raise ValueError(f"staged reference disagrees with original: {name}")
        result = gate.report(frozen, symbols, months, raw_manifest=strict_manifest, **limits)
    return {**result, "backfill_verification": {
        "previous_evidence_id": evidence["id"],
        "repaired": [{"symbol": s, "month": m} for s, m in sorted(repairs)],
        "active_inputs_written": False,
    }}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous_evidence", type=Path, help="blocked evidence report used to stage the repair")
    parser.add_argument("active_inputs", type=Path, help="the unchanged inputs from that report")
    parser.add_argument("bundle", type=Path, help="isolated bundle created by stage_twse_backfill")
    parser.add_argument("--existing-originals", type=Path, help="batch manifest for the non-repaired months")
    args = parser.parse_args(argv)
    try:
        result = verify_backfill(json.loads(_bounded_file(args.previous_evidence)),
                                 args.active_inputs, args.bundle, existing_originals=args.existing_originals)
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    return gate.EXIT_CODES[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
