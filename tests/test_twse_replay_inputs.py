from datetime import datetime, timedelta
import hashlib
import json

import pytest

from scripts import prepare_twse_replay_inputs as tool


def _source(symbol="2330", month="04"):
    return f"https://www.twse.com.tw/exchangeReport/STOCK_DAY?date=2024{month}10&response=html&stockNo={symbol}"


def _json_input(path, symbol="2330", month="04", days=("01", "02")):
    path.write_text(json.dumps({
        "stat": "OK", "title": f"113年{month}月 {symbol} 測試", "date": f"2024{month}01",
        "fields": ["日期", "開盤價", "最高價", "最低價"], "total": len(days),
        "data": [[f"113/{month}/{d}", "100", "101", "99"] for d in days],
    }, ensure_ascii=False), encoding="utf-8")
    return path


def _archive(root, monkeypatch, symbol, days):
    text = ["Datetime,Open,High,Low,Close,Volume"]
    for day in days:
        start = datetime.fromisoformat(f"2024-04-{day}T09:00:00+08:00")
        text.extend(f"{start + timedelta(minutes=i * 5)},100,101,99,100,100" for i in range(53))
    path = root / f"{symbol}.csv"
    path.write_text("\n".join(text) + "\n")
    monkeypatch.setitem(tool.ARCHIVE_SHA256, symbol, hashlib.sha256(path.read_bytes()).hexdigest())
    return path


@pytest.mark.parametrize("kind, content", [
    ("html", """<script>113年04月 2303 wrong</script><h2>113年04月 2330 台積電 各日成交資訊</h2>
    <table><tr><th>日期</th><th>開盤價</th><th>最高價</th><th>最低價</th></tr>
    <tr><td>113/04/02</td><td>1,100</td><td>1,101</td><td>1,099</td></tr>
    <tr><td>113/04/01</td><td>1,200</td><td>1,201</td><td>1,199</td></tr></table>"""),
    ("table", """113年04月 2330 台積電 各日成交資訊
日期 | 開盤價 | 最高價 | 最低價
--- | --- | --- | ---
113/04/02 | 1,100 | 1,101 | 1,099
113/04/01 | 1,200 | 1,201 | 1,199"""),
])
def test_imports_monthly_html_or_pasted_table_with_digests(tmp_path, kind, content):
    src = tmp_path / "source.txt"
    src.write_text(content, encoding="utf-8")
    root = tmp_path / "output"
    kwargs = dict(symbol="2330", period="2024-04", source=_source(), kind=kind)
    manifest = tool.import_reference(src, root, **kwargs)
    assert manifest == tool.import_reference(src, root, **kwargs)
    ref = root / "2330-2024-04.json"
    payload = json.loads(ref.read_bytes())
    assert payload["data"] == [["113/04/01", "1200", "1201", "1199"], ["113/04/02", "1100", "1101", "1099"]]
    assert manifest["raw_sha256"] == hashlib.sha256(src.read_bytes()).hexdigest()
    assert manifest["reference_sha256"] == hashlib.sha256(ref.read_bytes()).hexdigest()
    assert json.loads((root / "2330-2024-04.provenance.json").read_bytes()) == manifest

    src.write_text(content.replace("1,200", "1,199"), encoding="utf-8")
    with pytest.raises(ValueError, match="overwrite"):
        tool.import_reference(src, root, **kwargs)
    assert json.loads(ref.read_bytes()) == payload


@pytest.mark.parametrize("url", [
    "https://www.twse.com.tw.example.com/exchangeReport/STOCK_DAY?date=20240410&stockNo=2330",
    "http://www.twse.com.tw/exchangeReport/STOCK_DAY?date=20240410&stockNo=2330",
    "https://www.twse.com.tw/exchangeReport/STOCK_DAY?date=20240510&stockNo=2330",
    "https://www.twse.com.tw/exchangeReport/STOCK_DAY?date=20240410&stockNo=2303",
    "https://www.twse.com.tw/exchangeReport/STOCK_DAY?date=20240410&stockNo=2330&stockNo=2303",
])
def test_rejects_nonmatching_source_urls(tmp_path, url):
    with pytest.raises(ValueError, match="source URL"):
        tool.import_reference(tmp_path / "unused", tmp_path, symbol="2330", period="2024-04",
                              source=url, kind="json")


def test_rejects_wrong_month_duplicate_bad_price_and_error_pages(tmp_path):
    src = _json_input(tmp_path / "ref.json")
    saved = json.loads(src.read_bytes())
    def attempt(data, match):
        src.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        with pytest.raises(ValueError, match=match):
            tool.import_reference(src, tmp_path / "out", symbol="2330", period="2024-04",
                                  source=_source(), kind="json")
    attempt({**saved, "title": "113年04月 2303 聯電"}, "title")
    attempt({**saved, "data": [saved["data"][0]] * 2}, "duplicate")
    attempt({**saved, "data": [saved["data"][0], ["113/05/02", "100", "101", "99"]]}, "out-of-month")
    attempt({**saved, "data": [saved["data"][0], ["113/04/02", "100", "99", "101"]]}, "outside")
    attempt({**saved, "total": 99}, "total")
    src.write_text("<html>access denied</html>", encoding="utf-8")
    for kind in ("json", "html"):
        with pytest.raises(ValueError):
            tool.import_reference(src, tmp_path / "out", symbol="2330", period="2024-04",
                                  source=_source(), kind=kind)
    assert not (tmp_path / "out").exists()


def test_preflight_lists_missing_files_and_does_not_impute_dates(tmp_path, monkeypatch):
    a = _archive(tmp_path, monkeypatch, "2330", ("01", "02"))
    deliberately_bad = tmp_path / "2303.csv"
    deliberately_bad.write_text("not the pinned input")
    src = _json_input(tmp_path / "source.json")
    tool.import_reference(src, tmp_path, symbol="2330", period="2024-04", source=_source(), kind="json")
    result = tool.preflight(tmp_path, ["2330", "2303", "2002"], ["2024-04", "2024-05"])
    assert result["ready_for_replay"] is False
    issues = {(x.get("file"), x["issue"]) for x in result["blockers"]}
    assert ("2002.csv", "missing") in issues
    assert ("2303.csv", "checksum_mismatch") in issues
    assert ("2303-2024-04.json", "missing_reference") in issues
    assert ("2330-2024-05.json", "missing_reference") in issues
    assert result["symbols"]["2330"]["months"]["2024-04"]["accepted_sessions"] == 2
    assert result["common_dates_taipei"] == []
    assert a.is_file()


def test_preflight_preserves_actual_overlap_and_detects_changed_digest(tmp_path, monkeypatch):
    _archive(tmp_path, monkeypatch, "2330", ("01", "02"))
    _archive(tmp_path, monkeypatch, "2303", ("02", "03"))
    for symbol, days in (("2330", ("01", "02")), ("2303", ("02", "03"))):
        src = _json_input(tmp_path / "original.json", symbol=symbol, days=days)
        tool.import_reference(src, tmp_path, symbol=symbol, period="2024-04", source=_source(symbol), kind="json")
    check = tool.preflight(tmp_path, ["2330", "2303"], ["2024-04"], min_common_sessions=1,
                           require_provenance=True)
    assert check["ready_for_replay"] and check["common_dates_taipei"] == ["2024-04-02"]
    ref = tmp_path / "2330-2024-04.json"
    ref.write_bytes(ref.read_bytes() + b"\n")
    changed = tool.preflight(tmp_path, ["2330", "2303"], ["2024-04"], min_common_sessions=1)
    assert not changed["ready_for_replay"]
    assert any(b["issue"] == "provenance_invalid" for b in changed["blockers"])


def test_cli_returns_nonzero_and_reports_all_blockers_for_incomplete_bundle(tmp_path, capsys):
    exit_code = tool.main(["preflight", str(tmp_path), "--symbols", "2303", "2330",
                           "--months", "2024-04", "2024-05"])
    report = json.loads(capsys.readouterr().out)
    assert exit_code == 2 and len(report["blockers"]) == 7
