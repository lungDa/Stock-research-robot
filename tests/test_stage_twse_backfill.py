import hashlib
import json
from pathlib import Path

import pytest

from scripts import stage_twse_backfill as tool
from scripts.verify_twse_raw_references import verify_raw_references


def _evidence(*pairs):
    return {"scope": "cross_symbol_evidence_report", "status": "input_blocked", "tradable": False,
            "reference_requests": [{"symbol": s, "month": m} for s, m in pairs]}


def _csv(path, symbol, month="05", *, encoding="utf-8-sig", title=None, row_month=None):
    name = title or f"113年{month}月 {symbol} 各日成交資訊"
    path.write_text(f'"{name}",\n"日期","最高價","開盤價","最低價",\n'
                    f'"113/{row_month or month}/02","25","24.95","24.8",\n',
                    encoding=encoding)
    return path


def test_cli_identifies_same_filenames_and_stages_exact_originals(tmp_path, capsys):
    one, two, staging = [tmp_path / x for x in ("one", "two", "stage")]
    for path in (one, two, staging):
        path.mkdir()
    first = _csv(one / "證交所下載.csv", "2303", encoding="cp950")
    second = _csv(two / first.name, "2002")
    request = tmp_path / "evidence.json"
    request.write_text(json.dumps(_evidence(("2303", "2024-05"), ("2002", "2024-05"))), encoding="utf-8")
    sentinel = staging / "keep.json"
    sentinel.write_bytes(b"untouched")
    args = [str(request), str(staging), "--csv", str(first), str(second)]
    assert tool.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    manifest, refs = Path(result["manifest"]), Path(result["reference_dir"])
    originals = manifest.parent
    assert result["status"] == "staged" and result["imported"] == 2
    assert (originals / "2002-2024-05.csv").read_bytes() == second.read_bytes()
    assert (originals / "2303-2024-05.csv").read_bytes() == first.read_bytes()
    assert result["references"][1]["raw_sha256"] == hashlib.sha256(first.read_bytes()).hexdigest()
    assert not verify_raw_references(manifest, refs, ["2303", "2002"], ["2024-05"])["blockers"]
    assert sentinel.read_bytes() == b"untouched"

    assert tool.main(args) == 0
    retry = json.loads(capsys.readouterr().out)
    assert retry["bundle"] != result["bundle"]
    assert manifest.is_file() and (originals / "2002-2024-05.csv").is_file()
    assert list(one.iterdir()) == [first] and list(two.iterdir()) == [second]


@pytest.mark.parametrize(("case", "error"), [
    ("wrong_scope", "outside requested scope"),
    ("duplicate", "duplicate CSV"),
    ("missing", "missing requested CSVs: 2303 2024-05"),
    ("ambiguous_title", "one stock and month"),
    ("html_error", "title, header and daily data"),
    ("mismatched_rows", "out-of-month"),
    ("symlink", "regular file"),
])
def test_invalid_batch_never_creates_a_staging_bundle(tmp_path, case, error):
    staging = tmp_path / "stage"
    staging.mkdir()
    first = _csv(tmp_path / "download.csv", "2002")
    other = tmp_path / "download (1).csv"
    if case == "html_error":
        other.write_text("<html>not a report</html>", encoding="utf-8")
    elif case == "symlink":
        other.symlink_to(first)
    elif case != "missing":
        _csv(other, "2002" if case == "duplicate" else "2330" if case == "wrong_scope" else "2303",
             title="113年05月 2303 聯電 113年05月 2002 中鋼" if case == "ambiguous_title" else None,
             row_month="06" if case == "mismatched_rows" else None)
    report = _evidence(("2002", "2024-05"), ("2303", "2024-05"))
    with pytest.raises(ValueError, match=error):
        tool.stage_backfill(report, [first] if case == "missing" else [first, other], staging)
    assert not list(staging.iterdir())
    assert first.is_file()


def test_failed_write_cleanup_keeps_existing_bundle(tmp_path, monkeypatch):
    parent = tmp_path / "stage"
    parent.mkdir()
    existing = parent / "old-bundle"
    existing.mkdir()
    (existing / "keep").touch()
    source = _csv(tmp_path / "download.csv", "2002")

    def fail(*args):
        raise OSError("simulated staging failure")

    monkeypatch.setattr(tool, "import_batch", fail)
    with pytest.raises(OSError, match="simulated staging failure"):
        tool.stage_backfill(_evidence(("2002", "2024-05")), [source], parent)
    assert list(parent.iterdir()) == [existing]
    assert (existing / "keep").exists()
