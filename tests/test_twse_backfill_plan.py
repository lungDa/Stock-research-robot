import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts import plan_twse_backfill as tool
from scripts.prepare_twse_replay_inputs import import_batch


def _evidence(*pairs):
    return {
        "scope": "cross_symbol_evidence_report", "status": "input_blocked", "tradable": False,
        "reference_requests": [
            {"symbol": s, "month": m, "twse_request_url": "https://example.invalid/ignored",
             "expected_reference": "../../untrusted.json"} for s, m in pairs
        ],
    }


def _save(path, symbol, month, encoding="utf-8-sig"):
    path.write_text(f'"113年{month}月 {symbol} 各日成交資訊"\n'
                    '"日期","開盤價","最高價","最低價"\n'
                    f'"113/{month}/02","24.95","25","24.8"\n', encoding=encoding)


def test_report_requests_produce_ordered_expected_names_and_no_partial_batch(tmp_path):
    path = tmp_path / "2002-2024-05.csv"
    _save(path, "2002", "05")
    report = _evidence(("2303", "2024-06"), ("2002", "2024-05"), ("2303", "2024-05"))
    plan = tool.plan_backfill(report, tmp_path)
    assert plan["status"] == "input_blocked"
    assert plan["batch_manifest"] is None and plan["requested"] == 3 and plan["validated"] == 1
    a, b, c = plan["requests"]
    assert a["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert [r["status"] for r in (a, b, c)] == ["validated_csv", "missing", "missing"]
    assert b["expected_csv"] == "2303-2024-05.csv"
    url = urlsplit(c["twse_csv_url"])
    assert url.netloc == "www.twse.com.tw"
    assert parse_qs(url.query) == {"date": ["20240601"], "stockNo": ["2303"], "response": ["csv"]}
    assert set(f.name for f in tmp_path.iterdir()) == {path.name}


def test_cli_manifest_output_works_with_existing_batch_import(tmp_path, capsys):
    request = tmp_path / "evidence.json"
    request.write_text(json.dumps(_evidence(("2002", "2024-05"), ("2303", "2024-06"))), encoding="utf-8")
    original = tmp_path / "2303-2024-06.csv"
    _save(original, "2303", "06", encoding="cp950")
    args = [str(request), str(tmp_path), "--manifest-only"]
    assert tool.main(args) == 2
    capture = capsys.readouterr()
    assert capture.out == "" and json.loads(capture.err)["status"] == "input_blocked"
    _save(tmp_path / "2002-2024-05.csv", "2002", "05")
    assert tool.main(args) == 0
    capture = capsys.readouterr()
    plan = tmp_path / "batch.json"
    plan.write_text(capture.out, encoding="utf-8")
    assert capture.err == ""
    batch = import_batch(plan, tmp_path / "staging")
    assert [row["symbol"] for row in batch["references"]] == ["2002", "2303"]
    assert batch["references"][1]["raw_sha256"] == hashlib.sha256(original.read_bytes()).hexdigest()


@pytest.mark.parametrize("failure", ["wrong_symbol", "wrong_month", "html_error", "symlink", "directory"])
def test_on_disk_invalid_file_blocks_batch(tmp_path, failure):
    path = tmp_path / "2002-2024-05.csv"
    if failure == "html_error":
        path.write_text("<html>Request refused</html>", encoding="utf-8")
    elif failure == "symlink":
        other = tmp_path / "other.csv"
        _save(other, "2002", "05")
        path.symlink_to(other)
    elif failure == "directory":
        path.mkdir()
    else:
        _save(path, "2303" if failure == "wrong_symbol" else "2002", "06" if failure == "wrong_month" else "05")
    plan = tool.plan_backfill(_evidence(("2002", "2024-05")), tmp_path)
    assert plan["requests"][0]["status"] == "invalid"
    assert plan["batch_manifest"] is None


@pytest.mark.parametrize("pairs", [
    [("2002", "2024-05"), ("2002", "2024-05")],
    [("../2002", "2024-05")],
    [("2002", "../../05")],
    [("2002", "2024-13")],
    # One more than the batch limit (MAX_BATCH_REPORTS = 96).
    [("2002", f"{2010 + i // 12}-{i % 12 + 1:02d}") for i in range(97)],
])
def test_invalid_scope_rejected_before_opening_originals(tmp_path, monkeypatch, pairs):
    def unexpected(*args):
        pytest.fail("invalid request must not read an original")
    monkeypatch.setattr(tool, "_bounded_file", unexpected)
    with pytest.raises(ValueError):
        tool.plan_backfill(_evidence(*pairs), tmp_path)


def test_no_reference_requests_does_not_claim_complete_research(tmp_path):
    report = {**_evidence(), "status": "insufficient_oos_coverage"}
    del report["reference_requests"]
    plan = tool.plan_backfill(report, tmp_path)
    assert plan["status"] == "no_reference_requests"
    assert plan["batch_manifest"] is None and plan["validated"] == 0
