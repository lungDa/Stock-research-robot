from datetime import datetime, timedelta
import hashlib
import json

import pytest

from scripts import prepare_twse_replay_inputs as prepare
from scripts import report_cross_symbol_evidence as gate

SYMBOLS = ["2330", "2303"]
MONTHS = ["2024-04"]
WINDOW = {"train_sessions": 1, "test_sessions": 1, "min_train_trades": 1,
          "min_test_folds": 3, "min_test_trades": 3}


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    src = tmp_path / "local-source.json"
    for symbol in SYMBOLS:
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
