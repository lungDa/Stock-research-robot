from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path

import pytest

from scripts import prepare_twse_replay_inputs as prepare
from scripts import report_cross_symbol_evidence as gate

SYMBOLS = ["2330", "2303"]
MONTHS = ["2024-04"]
WINDOW = {"train_sessions": 1, "test_sessions": 1, "min_train_trades": 1,
          "min_test_folds": 3, "min_test_trades": 3}


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    for symbol in SYMBOLS:
        src = tmp_path / f"original-{symbol}.json"
        lines = ["Datetime,Open,High,Low,Close,Volume"]
        rows = []
        for day in range(1, 5):
            start = datetime.fromisoformat(f"2024-04-{day:02d}T09:00:00+08:00")
            rows.append([f"113/04/{day:02d}", "100", "103", "99"])
            for i in range(53):
                values = "100,103,99,102,200" if i == 21 else "100,101,99,100,100"
                lines.append(f"{start + timedelta(minutes=5*i)},{values}")
        archive = tmp_path / f"{symbol}.csv"
        archive.write_text("\n".join(lines) + "\n")
        monkeypatch.setitem(prepare.ARCHIVE_SHA256, symbol, hashlib.sha256(archive.read_bytes()).hexdigest())
        src.write_text(json.dumps({
            "stat": "OK", "title": f"113年04月 {symbol} 測試", "date": "20240401",
            "fields": ["日期", "開盤價", "最高價", "最低價"], "data": rows,
        }, ensure_ascii=False))
        prepare.import_reference(src, tmp_path, symbol=symbol, period="2024-04",
                                 source=f"https://www.twse.com.tw/exchangeReport/STOCK_DAY?date=20240401&stockNo={symbol}",
                                 kind="json")
    return tmp_path


def test_complete_report_is_descriptive_only_and_reproducible(evidence):
    r = gate.report(evidence, SYMBOLS, MONTHS, **WINDOW)
    assert r["status"] == "descriptive_report_ready" and r["tradable"] is False
    assert r["preflight"]["ready_for_replay"]
    assert set(r["test_coverage_by_symbol"]) == {"2303.TW", "2330.TW"}
    assert all(c["evaluated_folds"] == c["matched_test_trades"] == 3 for c in r["test_coverage_by_symbol"].values())
    assert len(r["evidence"]["sha256_by_file"]) == 6
    assert r == gate.report(evidence, list(reversed(SYMBOLS)), MONTHS, **WINDOW)
    assert all(model["selected"]["10"]["trades"] == model["baseline"]["10"]["trades"] == 3
               for model in r["out_of_sample"]["pooled_out_of_sample_by_symbol"].values())


def test_no_performance_when_any_stock_fails_reporting_threshold(evidence):
    r = gate.report(evidence, SYMBOLS, MONTHS, **{**WINDOW, "min_test_trades": 4})
    assert r["status"] == "insufficient_oos_coverage"
    assert all(items == ["matched_test_trades"] for items in r["below_reporting_threshold"].values())
    assert r["test_coverage_by_symbol"]["2330.TW"]["matched_test_trades"] == 3
    assert "out_of_sample" not in r and "net_twd" not in json.dumps(r)


def test_missing_reference_or_provenance_never_starts_evaluation(evidence, monkeypatch):
    (evidence / "2303-2024-04.json").unlink()
    (evidence / "2330-2024-04.provenance.json").unlink()
    def no_evaluation(*args, **kwargs):
        pytest.fail("a blocked bundle must not run the evaluator")
    monkeypatch.setattr(gate, "evaluate", no_evaluation)
    r = gate.report(evidence, SYMBOLS, MONTHS, **WINDOW)
    assert r["status"] == "input_blocked"
    assert {request["symbol"] for request in r["reference_requests"]} == {"2303", "2330"}
    assert all(request["twse_request_url"].startswith("https://www.twse.com.tw/") for request in r["reference_requests"])
    assert "out_of_sample" not in r and "test_coverage_by_symbol" not in r
    assert "2303-2024-04.json" not in r["evidence"]["sha256_by_file"]


def test_original_changes_after_preflight_do_not_change_frozen_evaluation(evidence, monkeypatch):
    old = gate.report(evidence, SYMBOLS, MONTHS, **WINDOW)
    original = gate.evaluate
    def mutate_original(frozen, *args, **kwargs):
        assert frozen != evidence
        source = evidence / "2330-2024-04.json"
        source.write_bytes(source.read_bytes() + b"\n")
        return original(frozen, *args, **kwargs)
    monkeypatch.setattr(gate, "evaluate", mutate_original)
    assert gate.report(evidence, SYMBOLS, MONTHS, **WINDOW) == old
    changed = gate.report(evidence, SYMBOLS, MONTHS, **WINDOW)
    assert changed["status"] == "input_blocked"
    assert changed["evidence"]["id"] != old["evidence"]["id"]
    assert any(row["issue"] == "provenance_invalid" for row in changed["preflight"]["blockers"])


def test_symlinks_not_copied_and_inconsistent_evaluator_is_blocked(evidence, monkeypatch):
    archive = evidence / "2303.csv"
    backup = evidence / "source.csv"
    archive.rename(backup)
    archive.symlink_to(backup)
    blocked = gate.report(evidence, SYMBOLS, MONTHS, **WINDOW)
    assert blocked["status"] == "input_blocked"
    assert {"file": "2303.csv", "issue": "input_snapshot_rejected"} in blocked["preflight"]["blockers"]
    archive.unlink()
    backup.rename(archive)
    actual = gate.evaluate
    def inconsistent(*args, **kwargs):
        evaluated = actual(*args, **kwargs)
        evaluated["common_dates_taipei"] = []
        return evaluated
    monkeypatch.setattr(gate, "evaluate", inconsistent)
    r = gate.report(evidence, SYMBOLS, MONTHS, **WINDOW)
    assert r["status"] == "evaluation_blocked" and "out_of_sample" not in r


def test_cli_distinguishes_input_blocked_sample_shortage_and_descriptive_report(evidence, capsys):
    base = [str(evidence), "--symbols", *SYMBOLS, "--months", *MONTHS,
            "--train-sessions", "1", "--test-sessions", "1", "--min-train-trades", "1"]
    assert gate.main(base + ["--min-test-trades", "3"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "descriptive_report_ready"
    assert gate.main(base) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "insufficient_oos_coverage"
    (evidence / "2303.csv").unlink()
    assert gate.main(base) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "input_blocked"


def _manifest(evidence, symbols=SYMBOLS):
    batch = evidence / "batch.json"
    entries = []
    for symbol in symbols:
        sidecar = json.loads((evidence / f"{symbol}-2024-04.provenance.json").read_bytes())
        entries.append(dict(file=f"original-{symbol}.json", symbol=symbol, period="2024-04",
                            source_url=sidecar["source_url"], format="json"))
    batch.write_text(json.dumps(entries), encoding="utf-8")
    return batch


def test_strict_raw_manifest_checks_every_file_and_binds_evidence_id(evidence, capsys):
    manifest = _manifest(evidence)
    args = [str(evidence), "--symbols", *SYMBOLS, "--months", *MONTHS,
            "--train-sessions", "1", "--test-sessions", "1", "--min-train-trades", "1",
            "--min-test-trades", "3", "--raw-manifest", str(manifest)]
    assert gate.main(args) == 0
    r = json.loads(capsys.readouterr().out)
    assert r == gate.report(evidence, list(reversed(SYMBOLS)), MONTHS, raw_manifest=manifest, **WINDOW)
    assert r["status"] == "descriptive_report_ready"
    assert r["raw_reference_audit"]["blockers"] == []
    for symbol in SYMBOLS:
        key = f"{symbol}-2024-04"
        digest = hashlib.sha256((evidence / f"original-{symbol}.json").read_bytes()).hexdigest()
        assert r["raw_reference_audit"]["references"][key] == {"sha256": digest, "status": "verified"}
        assert r["evidence"]["raw_inputs"]["sha256_by_reference"][key] == digest
    normal = gate.report(evidence, SYMBOLS, MONTHS, **WINDOW)
    assert normal["out_of_sample"] == r["out_of_sample"]
    assert normal["evidence"]["id"] != r["evidence"]["id"]
    assert str(evidence) not in json.dumps(r)


@pytest.mark.parametrize("action,issue", [
    ("changed_raw_bytes", "raw_hash_mismatch"),
    ("forged_reference_and_digest", "raw_reference_mismatch"),
    ("swapped_reports", "raw_report_invalid"),
    ("missing_file", "raw_file_unavailable"),
    ("symlink", "raw_file_unavailable"),
    ("over_limit", "raw_file_unavailable"),
    ("partial_manifest", "raw_entry_missing"),
    ("extra_entry", "raw_entry_outside_scope"),
    ("wrong_source", "raw_provenance_mismatch"),
    ("duplicate", "raw_manifest_invalid"),
    ("traversal", "raw_manifest_invalid"),
    ("missing_manifest", "raw_manifest_invalid"),
])
def test_raw_failures_stop_evaluation(evidence, monkeypatch, action, issue):
    manifest = _manifest(evidence)
    entries = json.loads(manifest.read_bytes())
    src = evidence / "original-2303.json"
    ref = evidence / "2303-2024-04.json"
    if action == "changed_raw_bytes":
        src.write_bytes(src.read_bytes() + b"\n")
    elif action == "forged_reference_and_digest":
        changed = json.loads(ref.read_bytes())
        changed["data"][0][2] = "104"
        ref.write_text(json.dumps(changed), encoding="utf-8")
        sidecar = evidence / "2303-2024-04.provenance.json"
        metadata = json.loads(sidecar.read_bytes())
        metadata["reference_sha256"] = hashlib.sha256(ref.read_bytes()).hexdigest()
        sidecar.write_text(json.dumps(metadata), encoding="utf-8")
        assert gate.report(evidence, SYMBOLS, MONTHS, **WINDOW)["preflight"]["ready_for_replay"]
    elif action == "swapped_reports":
        src.write_bytes((evidence / "original-2330.json").read_bytes())
    elif action in {"missing_file", "symlink"}:
        src.unlink()
        if action == "symlink":
            src.symlink_to(evidence / "original-2330.json")
    elif action == "over_limit":
        src.write_bytes(b"x" * (prepare.MAX_REPORT_BYTES + 1))
    elif action == "partial_manifest":
        _manifest(evidence, symbols=["2330"])
    elif action == "extra_entry":
        entries.append({**entries[0], "symbol": "2002",
                        "source_url": entries[0]["source_url"].replace("2330", "2002")})
    elif action == "wrong_source":
        entries[1]["source_url"] += "&response=json"
    elif action == "duplicate":
        entries.append(entries[0])
    elif action == "traversal":
        entries[0]["file"] = "../original.json"
    elif action == "missing_manifest":
        manifest.unlink()
    if action in {"extra_entry", "wrong_source", "duplicate", "traversal"}:
        manifest.write_text(json.dumps(entries), encoding="utf-8")
    def unexpected(*args, **kwargs):
        pytest.fail("strict report must never evaluate unverified originals")
    monkeypatch.setattr(gate, "evaluate", unexpected)
    r = gate.report(evidence, SYMBOLS, MONTHS, raw_manifest=manifest, **WINDOW)
    assert r["status"] == "input_blocked"
    assert issue in {row["issue"] for row in r["raw_reference_audit"]["blockers"]}
    assert "out_of_sample" not in r and "net_twd" not in json.dumps(r)


def test_strict_cli_replays_phase12_cp950_batch(evidence, capsys):
    manifest = _manifest(evidence)
    entries = json.loads(manifest.read_bytes())
    for entry in entries:
        symbol = entry["symbol"]
        for suffix in (".json", ".provenance.json"):
            (evidence / f"{symbol}-2024-04{suffix}").unlink()
        entry.update(file=f"{symbol}-twse.csv", format="csv")
        daily = ['"日期","開盤價","最高價","最低價"']
        daily.extend(f'"113/04/{d:02d}","100","103","99"' for d in range(1, 5))
        (evidence / entry["file"]).write_text(f'"113年04月 {symbol} 各日成交資訊"\n' + "\n".join(daily) + "\n",
                                             encoding="cp950")
    manifest.write_text(json.dumps(entries), encoding="utf-8")
    prepare.import_batch(manifest, evidence)
    args = [str(evidence), "--symbols", *SYMBOLS, "--months", *MONTHS, "--raw-manifest", str(manifest),
            "--train-sessions", "1", "--test-sessions", "1", "--min-train-trades", "1"]
    assert gate.main(args) == 3
    r = json.loads(capsys.readouterr().out)
    assert r["raw_reference_audit"]["blockers"] == []
    assert r["status"] == "insufficient_oos_coverage"
    assert "out_of_sample" not in r
    (evidence / entries[0]["file"]).unlink()
    assert gate.main(args) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "input_blocked"


def test_matching_raw_hash_cannot_hide_month_row_lost_from_both_files(evidence, monkeypatch):
    src = evidence / "original-2303.json"
    values = json.loads(src.read_bytes())
    values["data"].pop(1)
    src.write_text(json.dumps(values, ensure_ascii=False), encoding="utf-8")
    ref = evidence / "2303-2024-04.json"
    ref.unlink()
    sidecar = evidence / "2303-2024-04.provenance.json"
    source_url = json.loads(sidecar.read_bytes())["source_url"]
    sidecar.unlink()
    prepare.import_reference(src, evidence, symbol="2303", period="2024-04", source=source_url, kind="json")

    def unexpected(*args, **kwargs):
        pytest.fail("a matching raw file with missing reference dates must not run the evaluator")

    monkeypatch.setattr(gate, "evaluate", unexpected)
    r = gate.report(evidence, SYMBOLS, MONTHS, raw_manifest=_manifest(evidence), **WINDOW)
    assert r["status"] == "input_blocked"
    assert r["raw_reference_audit"]["references"]["2303-2024-04"]["status"] == "verified"
    assert r["preflight"]["common_dates_taipei"] == ["2024-04-01", "2024-04-03", "2024-04-04"]
    assert {"symbol": "2303", "file": "2303-2024-04.json", "issue": "intraday_dates_missing_from_reference",
            "dates": ["2024-04-02"]} in r["preflight"]["blockers"]
    assert [x["symbol"] for x in r["reference_requests"]] == ["2303"]
    assert "out_of_sample" not in r


@pytest.fixture
def staged_repair(evidence, tmp_path):
    from scripts.stage_twse_backfill import stage_backfill
    keep = _manifest(evidence, symbols=["2330"])
    for suffix in (".json", ".provenance.json"):
        (evidence / f"2303-2024-04{suffix}").unlink()
    previous = gate.report(evidence, SYMBOLS, MONTHS, **WINDOW)
    staging = tmp_path / "stage"
    staging.mkdir()
    csv = tmp_path / "uploaded-original.csv"
    csv.write_text("113年04月 2303 聯電 各日成交資訊\n"
                   "日期,開盤價,最高價,最低價\n"
                   + "".join(f"113/04/{day:02d},100,103,99\n" for day in range(1, 5)), encoding="cp950")
    stage = stage_backfill(previous, [csv], staging)
    assert previous["status"] == "input_blocked"
    return previous, evidence, Path(stage["bundle"]), keep


def test_staged_repair_reruns_same_gates_without_promoting(staged_repair, capsys):
    from scripts import verify_staged_twse_backfill as tool
    previous, active, stage, keep = staged_repair
    command_input = active / "prior-evidence.json"
    command_input.write_text(json.dumps(previous, ensure_ascii=False), encoding="utf-8")
    untouched = {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in active.iterdir() if f.is_file()}
    assert tool.main([str(command_input), str(active), str(stage), "--existing-originals", str(keep)]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["status"] == "descriptive_report_ready" and not r["tradable"]
    assert r["evidence"]["recipe"] == previous["evidence"]["recipe"]
    assert r["backfill_verification"]["previous_evidence_id"] == previous["evidence"]["id"]
    assert r["backfill_verification"]["repaired"] == [{"symbol": "2303", "month": "2024-04"}]
    assert len(r["test_coverage_by_symbol"]) == 2
    assert r["raw_reference_audit"]["blockers"] == []
    assert tool.verify_backfill(previous, active, stage, existing_originals=keep) == r
    assert untouched == {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in active.iterdir() if f.is_file()}


@pytest.mark.parametrize("reason,pattern", [
    ("stale_active", "active inputs changed"),
    ("changed_staged_copy", "staged reference disagrees"),
    ("missing_staged_raw", "expected a regular file"),
    ("incomplete_existing_manifest", "existing manifest"),
    ("wrong_scope", "staged manifest"),
])
def test_staged_repair_rejects_inconsistent_inputs(staged_repair, reason, pattern):
    from scripts import verify_staged_twse_backfill as tool
    previous, active, stage, keep = staged_repair
    if reason == "stale_active":
        path = active / "2330.csv"
        path.write_bytes(path.read_bytes() + b"\n")
    elif reason == "changed_staged_copy":
        path = stage / "references" / "2303-2024-04.json"
        path.write_bytes(path.read_bytes() + b"\n")
    elif reason == "missing_staged_raw":
        (stage / "originals" / "2303-2024-04.csv").unlink()
    elif reason == "incomplete_existing_manifest":
        keep = None
    else:
        manifest = stage / "originals" / "batch.json"
        data = json.loads(manifest.read_bytes())
        data[0]["symbol"] = "2330"
        data[0]["source_url"] = data[0]["source_url"].replace("2303", "2330")
        manifest.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match=pattern):
        tool.verify_backfill(previous, active, stage, existing_originals=keep)
    assert not (active / "2303-2024-04.json").exists()


def test_staged_repairs_do_not_bypass_sample_gate(staged_repair):
    from scripts import verify_staged_twse_backfill as tool
    previous, active, stage, keep = staged_repair
    prior = gate.report(active, SYMBOLS, MONTHS, **{**WINDOW, "min_test_trades": 4})
    r = tool.verify_backfill(prior, active, stage, existing_originals=keep)
    assert r["status"] == "insufficient_oos_coverage" and "out_of_sample" not in r
    assert r["evidence"]["recipe"] == prior["evidence"]["recipe"]


def test_summary_consumes_guard_and_staged_verification_outputs(staged_repair):
    from scripts import summarize_cross_symbol_evidence as ui
    from scripts import verify_staged_twse_backfill as repair
    previous, active, stage, keep = staged_repair
    blocked = ui.render_summary(previous)
    assert "2303-2024-04.csv" in blocked and "未產出績效" in blocked
    repaired = repair.verify_backfill(previous, active, stage, existing_originals=keep)
    ready = ui.render_summary(repaired)
    assert "描述性報告門檻" in ready
    assert "達門檻" in ready and "net_twd" not in ready


def test_volume_stress_is_fingerprinted_and_keeps_performance_hidden(evidence):
    before = gate.report(evidence, SYMBOLS, MONTHS, **WINDOW)
    stressed = gate.report(evidence, SYMBOLS, MONTHS, max_participation_bps=100, **WINDOW)
    assert stressed["evidence"]["recipe"]["max_participation_bps"] == 100
    assert stressed["evidence"]["id"] != before["evidence"]["id"]
    assert stressed["preflight"] == before["preflight"]
    assert stressed["status"] == "insufficient_oos_coverage" and "out_of_sample" not in stressed
    assert stressed["volume_stress"]["excluded_matched_signals_by_symbol"] == {"2303.TW": 4, "2330.TW": 4}
    assert stressed == gate.report(evidence, SYMBOLS, MONTHS, max_participation_bps=100, **WINDOW)


def test_staged_repair_reuses_participation_cap(staged_repair):
    from scripts import verify_staged_twse_backfill as tool
    _, active, stage, keep = staged_repair
    previous = gate.report(active, SYMBOLS, MONTHS, max_participation_bps=100, **WINDOW)
    repaired = tool.verify_backfill(previous, active, stage, existing_originals=keep)
    assert repaired["evidence"]["recipe"] == previous["evidence"]["recipe"]
    assert repaired["volume_stress"]["minimum_reported_volume_per_bar"] == 100000
    assert repaired["status"] == "insufficient_oos_coverage"


def test_v2_pooled_recipe_has_its_own_evidence_id_and_v1_id_is_unchanged(evidence):
    v1 = gate.report(evidence, SYMBOLS, MONTHS, **WINDOW)
    explicit = gate.report(evidence, SYMBOLS, MONTHS, peer_rule="each", **WINDOW)
    v2 = gate.report(evidence, SYMBOLS, MONTHS, peer_rule="pooled", **WINDOW)
    assert v1 == explicit and "peer_rule" not in v1["evidence"]["recipe"]
    assert v2["evidence"]["recipe"]["peer_rule"] == "pooled"
    assert v2["evidence"]["id"] != v1["evidence"]["id"]
    assert v2["out_of_sample"]["ranking_method"] == "pooled_mean_net_bps"
    assert all("evaluated_folds_single_active_peer" in c for c in v2["test_coverage_by_symbol"].values())
    with pytest.raises(ValueError):
        gate.report(evidence, SYMBOLS, MONTHS, peer_rule="any", **WINDOW)


def test_v2_keeps_fold_diagnostics_without_performance_when_short(evidence):
    r = gate.report(evidence, SYMBOLS, MONTHS, peer_rule="pooled", **{**WINDOW, "min_test_trades": 4})
    assert r["status"] == "insufficient_oos_coverage" and "out_of_sample" not in r
    fold = r["peer_training_by_fold"][0]["held_out"]["2330.TW"]
    assert {"status", "train_trades_by_symbol", "total_peer_train_trades", "active_peer_count"} <= set(fold)
    assert "net_twd" not in json.dumps(r) and "comparison" not in json.dumps(r)


def test_registered_v2_below_v1_maximal_trades_is_blocked_as_an_error(evidence, monkeypatch):
    monkeypatch.setattr(gate, "V2_REGISTERED", {"symbols": sorted(SYMBOLS), "months": MONTHS})
    monkeypatch.setattr(gate, "V1_MAXIMAL_TRADES", {"2303.TW": 1, "2330.TW": 99})
    for name, value in (("DEFAULT_TRAIN_SESSIONS", 1), ("DEFAULT_TEST_SESSIONS", 1),
                        ("DEFAULT_MIN_TRAIN_TRADES", 1), ("DEFAULT_MIN_TEST_FOLDS", 3), ("DEFAULT_MIN_TEST_TRADES", 3)):
        monkeypatch.setattr(gate, name, value)
    r = gate.report(evidence, SYMBOLS, MONTHS, peer_rule="pooled", **WINDOW)
    assert r["status"] == "evaluation_blocked" and r["below_v1_maximal_trades"] == {"2330.TW": 3}
    assert "out_of_sample" not in r
    # v1 runs are never subject to this check.
    assert gate.report(evidence, SYMBOLS, MONTHS, **WINDOW)["status"] == "descriptive_report_ready"


def test_registered_v2_months_match_the_workflow_preset():
    # Plain-text read: the CI image has no YAML library.
    import re
    text = Path(".github/workflows/day-trader-evidence.yml").read_text(encoding="utf-8")
    block = re.search(r"MAXIMAL_MONTHS: >-\n((?:\s{8}\S.*\n)+)", text).group(1)
    assert block.split() == gate.V2_REGISTERED["months"]
    assert re.search(r"SYMBOLS: '([^']+)'", text).group(1).split() == gate.V2_REGISTERED["symbols"]


def test_staged_repair_keeps_the_v2_peer_rule(staged_repair):
    from scripts import verify_staged_twse_backfill as tool
    previous, active, stage, keep = staged_repair
    prior = gate.report(active, SYMBOLS, MONTHS, peer_rule="pooled", **WINDOW)
    r = tool.verify_backfill(prior, active, stage, existing_originals=keep)
    assert r["evidence"]["recipe"] == prior["evidence"]["recipe"]
    assert r["evidence"]["recipe"]["peer_rule"] == "pooled"
