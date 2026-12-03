"""Reproduce frozen research references from bounded local report originals."""
import hashlib
import json
import os
import stat

from scripts.prepare_twse_replay_inputs import (
    MAX_REPORT_BYTES, normalize_reference, parse_batch_manifest,
)


def _bounded_file(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("expected a regular file without symlinks")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("expected a regular file")
        raw = stream.read(MAX_REPORT_BYTES + 1)
    if not raw or len(raw) > MAX_REPORT_BYTES:
        raise ValueError("empty or oversized file")
    return raw


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _match(entry, raw, frozen, stem):
    try:
        expected, manifest = normalize_reference(raw, symbol=entry["symbol"],
                                                 period=entry["period"], source=entry["source_url"],
                                                 kind=entry["format"])
    except (ValueError, ArithmeticError, RecursionError):
        return "raw_report_invalid"
    try:
        actual = _bounded_file(frozen / f"{stem}.json")
        sidecar_bytes = _bounded_file(frozen / f"{stem}.provenance.json")
        sidecar = json.loads(sidecar_bytes)
    except (OSError, ValueError, RecursionError):
        return "raw_reference_unavailable"
    if not isinstance(sidecar, dict) or sidecar.get("raw_sha256") != manifest["raw_sha256"]:
        return "raw_hash_mismatch"
    if expected != actual:
        return "raw_reference_mismatch"
    if sidecar != manifest:
        return "raw_provenance_mismatch"
    return "verified"


def verify_raw_references(manifest_path, frozen, symbols, months):
    """Bind the exact originals to normalized files in the evaluation snapshot."""
    scope = {(s, m) for s in symbols for m in months}
    manifest_sha = None
    try:
        raw_manifest = _bounded_file(manifest_path)
        manifest_sha = _sha(raw_manifest)
        entries = parse_batch_manifest(raw_manifest)
    except (OSError, ValueError, RecursionError):
        return {"manifest_sha256": manifest_sha, "references": {},
                "blockers": [{"issue": "raw_manifest_invalid"}]}
    by_key = {(e["symbol"], e["period"]): e for e in entries}
    blockers = [{"symbol": s, "month": m, "issue": "raw_entry_outside_scope"}
                for s, m in sorted(by_key.keys() - scope)]
    references = {}
    for symbol, month in sorted(scope):
        stem = f"{symbol}-{month}"
        item = {"sha256": None}
        references[stem] = item
        entry = by_key.get((symbol, month))
        if entry is None:
            issue = "raw_entry_missing"
        else:
            try:
                raw = _bounded_file(manifest_path.parent / entry["file"])
            except (OSError, ValueError):
                issue = "raw_file_unavailable"
            else:
                item["sha256"] = _sha(raw)
                issue = _match(entry, raw, frozen, stem)
        item["status"] = issue
        if issue != "verified":
            blockers.append({"symbol": symbol, "month": month, "file": f"{stem}.json", "issue": issue})
    return {"manifest_sha256": manifest_sha, "references": references, "blockers": blockers}
