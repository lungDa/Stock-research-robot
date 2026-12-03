"""Stage explicitly provided TWSE CSV originals into a new isolated repair bundle."""
import argparse
import json
from pathlib import Path
import shutil
from tempfile import mkdtemp

from scripts.plan_twse_backfill import csv_batch_entry, requested_pairs
from scripts.prepare_twse_replay_inputs import (
    MAX_BATCH_REPORTS, csv_reference_identity, import_batch, normalize_reference,
)
from scripts.verify_twse_raw_references import _bounded_file


def stage_backfill(evidence, sources, output_parent):
    """Verify the entire requested scope before creating a new output directory."""
    expected = set(requested_pairs(evidence))
    if not expected:
        raise ValueError("no TWSE monthly reports requested")
    if not 1 <= len(sources) <= MAX_BATCH_REPORTS:
        raise ValueError(f"provide 1 to {MAX_BATCH_REPORTS} CSV originals")
    if output_parent.is_symlink() or not output_parent.is_dir():
        raise ValueError("provide an existing staging parent directory, not a symlink")

    snapshots = {}
    for i, source in enumerate(sources, 1):
        try:
            raw = _bounded_file(source)
            key = csv_reference_identity(raw)
            if key not in expected:
                raise ValueError(f"stock/month outside requested scope: {' '.join(key)}")
            if key in snapshots:
                raise ValueError(f"duplicate CSV for stock/month: {' '.join(key)}")
            entry = csv_batch_entry(*key)
            normalize_reference(raw, symbol=key[0], period=key[1], source=entry["source_url"], kind="csv")
            snapshots[key] = raw, entry
        except (OSError, ValueError, ArithmeticError, RecursionError) as exc:
            raise ValueError(f"CSV input {i} failed: {exc}") from exc
    missing = expected - snapshots.keys()
    if missing:
        raise ValueError("missing requested CSVs: " + ", ".join(f"{s} {m}" for s, m in sorted(missing)))

    bundle = Path(mkdtemp(prefix="twse-backfill-", dir=output_parent))
    originals = bundle / "originals"
    refs = bundle / "references"
    manifest = originals / "batch.json"
    try:
        originals.mkdir()
        batch = []
        for key in sorted(snapshots):
            raw, entry = snapshots[key]
            with (originals / entry["file"]).open("xb") as output:
                output.write(raw)
            batch.append(entry)
        with manifest.open("x", encoding="utf-8") as output:
            json.dump(batch, output, ensure_ascii=False, indent=2)
            output.write("\n")
        imported = import_batch(manifest, refs)
    except (OSError, ValueError, ArithmeticError, RecursionError):
        shutil.rmtree(bundle)
        raise

    return {"scope": "twse_backfill_stage", "status": "staged", "bundle": str(bundle),
            "manifest": str(manifest), "reference_dir": str(refs), **imported}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path, help="JSON from the guarded evidence report")
    parser.add_argument("staging_parent", type=Path, help="existing directory for a new isolated bundle")
    parser.add_argument("--csv", type=Path, nargs="+", required=True, help="original CSV files, in any order")
    args = parser.parse_args(argv)
    try:
        result = stage_backfill(json.loads(_bounded_file(args.evidence)), args.csv, args.staging_parent)
    except (OSError, ValueError, ArithmeticError, RecursionError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
