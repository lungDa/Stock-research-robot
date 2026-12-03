"""Plan a local CSV backfill from a guarded cross-stock evidence report."""
import argparse
import json
from pathlib import Path
import sys
from urllib.parse import urlencode

from scripts.prepare_twse_replay_inputs import (
    ARCHIVE_SHA256, MAX_BATCH_REPORTS, _month, normalize_reference,
)
from scripts.verify_twse_raw_references import _bounded_file

TWSE_QUERY = "https://www.twse.com.tw/zh/trading/historical/stock-day.html"
TWSE_REPORT = "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY"


def requested_pairs(evidence):
    if not isinstance(evidence, dict) or evidence.get("scope") != "cross_symbol_evidence_report":
        raise ValueError("expected a guarded cross-stock evidence report")
    requests = evidence.get("reference_requests", [])
    if not isinstance(requests, list) or len(requests) > MAX_BATCH_REPORTS:
        raise ValueError(f"expected at most {MAX_BATCH_REPORTS} report requests per batch")
    if requests and (evidence.get("status") != "input_blocked" or evidence.get("tradable") is not False):
        raise ValueError("reference requests require an input-blocked research report")
    seen = set()
    for item in requests:
        if not isinstance(item, dict):
            raise ValueError("invalid report request")
        symbol, period = item.get("symbol"), item.get("month")
        if not isinstance(symbol, str) or symbol not in ARCHIVE_SHA256 or not isinstance(period, str):
            raise ValueError("invalid requested stock or month")
        _month(period)
        if (symbol, period) in seen:
            raise ValueError("duplicate requested stock/month")
        seen.add((symbol, period))
    return sorted(seen)


def csv_batch_entry(symbol, period):
    name = f"{symbol}-{period}.csv"
    query = urlencode({"date": period.replace("-", "") + "01", "stockNo": symbol, "response": "csv"})
    return {"file": name, "symbol": symbol, "period": period,
            "source_url": f"{TWSE_REPORT}?{query}", "format": "csv"}


def plan_backfill(evidence, downloads):
    """Only inspect expected local names; plan without fetching or writing files."""
    slots, batch = [], []
    for symbol, period in requested_pairs(evidence):
        entry = csv_batch_entry(symbol, period)
        name, source = entry["file"], entry["source_url"]
        original = downloads / name
        slot = {"symbol": symbol, "month": period, "expected_csv": name, "twse_csv_url": source}
        if not original.exists() and not original.is_symlink():
            slot["status"] = "missing"
        else:
            try:
                raw = _bounded_file(original)
                _, manifest = normalize_reference(raw, symbol=symbol, period=period, source=source, kind="csv")
            except (OSError, ValueError, ArithmeticError, RecursionError):
                slot["status"] = "invalid"
            else:
                slot.update(status="validated_csv", rows=manifest["rows"], sha256=manifest["raw_sha256"])
                batch.append(entry)
        slots.append(slot)
    ready = bool(slots) and len(batch) == len(slots)
    status = "ready_for_import" if ready else "input_blocked" if slots else "no_reference_requests"
    return {"scope": "twse_backfill_plan", "status": status, "twse_query_page": TWSE_QUERY,
            "requested": len(slots), "validated": len(batch), "requests": slots,
            "batch_manifest": batch if ready else None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path, help="JSON emitted by report_cross_symbol_evidence")
    parser.add_argument("downloads", type=Path, help="directory with the original CSVs")
    parser.add_argument("--manifest-only", action="store_true", help="emit a batch only when all reports validate")
    args = parser.parse_args(argv)
    try:
        plan = plan_backfill(json.loads(_bounded_file(args.evidence)), args.downloads)
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(str(exc))
    ready = plan["status"] == "ready_for_import"
    blocked = plan["status"] == "input_blocked" or (args.manifest_only and not ready)
    output = plan["batch_manifest"] if args.manifest_only and ready else plan
    stream = sys.stderr if args.manifest_only and blocked else sys.stdout
    print(json.dumps(output, ensure_ascii=False, allow_nan=False, indent=2), file=stream)
    return 2 if blocked else 0


if __name__ == "__main__":
    raise SystemExit(main())
