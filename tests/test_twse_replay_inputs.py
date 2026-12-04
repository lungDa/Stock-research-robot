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


def _csv_input(path, symbol="2330", month="04", encoding="utf-8-sig"):
    path.write_text(
        f'"113年{month}月 {symbol} 各日成交資訊",\n'
        '"日期","成交股數","開盤價","最高價","最低價","收盤價",\n'
        f'"113/{month}/02","2,345","100","101","99","100",\n'
        f'"113/{month}/01","2,346","100","101","99","100",\n'
        '\n"說明：測試用註記",\n"1. 測試說明",\n',
        encoding=encoding,
    )
    return path


@pytest.mark.parametrize("encoding", ["utf-8-sig", "cp950"])
def test_batch_uses_exact_csv_bytes_and_passes_preflight(tmp_path, monkeypatch, capsys, encoding):
    root = tmp_path / "inputs"
    root.mkdir()
    symbols = ["2330", "2303"]
    entries = []
    for symbol in symbols:
        _archive(root, monkeypatch, symbol, ("01", "02"))
        src = _csv_input(tmp_path / f"{symbol}-raw.csv", symbol=symbol, encoding=encoding)
        entries.append(dict(file=src.name, symbol=symbol, period="2024-04",
                            source_url=_source(symbol), format="csv"))

    manifest = tmp_path / "batch.json"
    manifest.write_text(json.dumps(entries), encoding="utf-8")
    args = ["import-batch", str(manifest), str(root)]
    assert tool.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["imported"] == 2
    assert report["references"][1]["raw_sha256"] == hashlib.sha256(src.read_bytes()).hexdigest()
    assert tool.main(args) == 0
    assert json.loads(capsys.readouterr().out) == report
    gate = tool.preflight(root, symbols, ["2024-04"], min_common_sessions=2, require_provenance=True)
    assert gate["ready_for_replay"]
    assert gate["common_dates_taipei"] == ["2024-04-01", "2024-04-02"]


@pytest.mark.parametrize("issue, error", [
    ("wrong_stock", "title"), ("wrong_month", "title"), ("missing_file", "regular report"),
    ("symlink", "regular report"), ("unsafe_path", "simple filename"),
    ("duplicate_entry", "duplicate stock/month"), ("existing_output", "overwrite"),
    ("rows_after_footer", "after TWSE CSV footnotes"), ("malformed_csv", "malformed TWSE CSV"),
])
def test_batch_refuses_to_write_first_report_when_second_fails(tmp_path, issue, error):
    root = tmp_path / "out"
    first = _csv_input(tmp_path / "first.csv")
    other = tmp_path / "other.csv"
    if issue == "symlink":
        other.symlink_to(first)
    elif issue != "missing_file":
        _csv_input(other, symbol="2002" if issue == "wrong_stock" else "2303",
                   month="05" if issue == "wrong_month" else "04")
    if issue in {"rows_after_footer", "malformed_csv"}:
        with other.open("a", encoding="utf-8") as stream:
            stream.write('"113/04/03","5","100","101","99","100",\n' if issue == "rows_after_footer" else '"')
    entries = [
        dict(file=first.name, symbol="2330", period="2024-04", source_url=_source(), format="csv"),
        dict(file="../other.csv" if issue == "unsafe_path" else other.name,
             symbol="2303", period="2024-04", source_url=_source("2303"), format="csv"),
    ]
    if issue == "duplicate_entry":
        entries[1] = {**entries[0], "file": other.name}
    if issue == "existing_output":
        root.mkdir()
        (root / "2303-2024-04.json").write_text("existing", encoding="utf-8")
    manifest = tmp_path / "batch.json"
    manifest.write_text(json.dumps(entries), encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        tool.import_batch(manifest, root)
    assert not (root / "2330-2024-04.json").exists()
    assert not (root / "2330-2024-04.provenance.json").exists()


def test_preflight_blocks_partial_reference_even_with_enough_overlap(tmp_path, monkeypatch):
    _archive(tmp_path, monkeypatch, "2330", ("01", "02", "03"))
    _archive(tmp_path, monkeypatch, "2303", ("01", "02", "03"))
    for symbol, listed in (("2330", ("01", "03")), ("2303", ("01", "02", "03"))):
        src = _json_input(tmp_path / f"original-{symbol}.json", symbol=symbol, days=listed)
        tool.import_reference(src, tmp_path, symbol=symbol, period="2024-04", source=_source(symbol), kind="json")
    result = tool.preflight(tmp_path, ["2330", "2303"], ["2024-04"], min_common_sessions=2,
                            require_provenance=True)
    assert result["common_dates_taipei"] == ["2024-04-01", "2024-04-03"]
    assert not result["ready_for_replay"]
    assert result["blockers"] == [{"symbol": "2330", "file": "2330-2024-04.json",
                                   "issue": "intraday_dates_missing_from_reference", "dates": ["2024-04-02"]}]
    check = result["symbols"]["2330"]["months"]["2024-04"]
    assert check["status"] == "incomplete_reference" and check["intraday_without_reference"] == ["2024-04-02"]


def test_preflight_uses_taipei_regular_grid_and_reports_reference_only_dates(tmp_path, monkeypatch):
    archive = _archive(tmp_path, monkeypatch, "2330", ("01",))
    with archive.open("a", encoding="utf-8") as stream:
        # UTC timestamps: 04/02 09:00 is on grid, 04/03 16:00 and 04/04 09:01 are not.
        stream.write("2024-04-02T01:00:00+00:00,100,101,99,100,100\n"
                     "2024-04-03T08:00:00+00:00,100,101,99,100,100\n"
                     "2024-04-04T01:01:00+00:00,100,101,99,100,100\n"
                     "2024-05-01T01:00:00+00:00,100,101,99,100,100\n")
    monkeypatch.setitem(tool.ARCHIVE_SHA256, "2330", hashlib.sha256(archive.read_bytes()).hexdigest())
    src = _json_input(tmp_path / "source.json", days=("01", "05"))
    tool.import_reference(src, tmp_path, symbol="2330", period="2024-04", source=_source(), kind="json")
    result = tool.preflight(tmp_path, ["2330"], ["2024-04"], min_common_sessions=1, require_provenance=True)
    check = result["symbols"]["2330"]["months"]["2024-04"]
    assert check["intraday_without_reference"] == ["2024-04-02"]
    assert check["reference_without_intraday"] == ["2024-04-05"]
    assert check["rejected_sessions"] == {"2024-04-05": "missing or duplicate five-minute interval"}
    assert result["common_dates_taipei"] == ["2024-04-01"]


def test_reference_only_date_remains_diagnostic_if_other_days_suffice(tmp_path, monkeypatch):
    _archive(tmp_path, monkeypatch, "2330", ("01",))
    src = _json_input(tmp_path / "source.json", days=("01", "02"))
    tool.import_reference(src, tmp_path, symbol="2330", period="2024-04", source=_source(), kind="json")
    result = tool.preflight(tmp_path, ["2330"], ["2024-04"], min_common_sessions=1, require_provenance=True)
    assert result["ready_for_replay"]
    check = result["symbols"]["2330"]["months"]["2024-04"]
    assert check["reference_without_intraday"] == ["2024-04-02"]
    assert check["intraday_without_reference"] == []


@pytest.mark.parametrize("suffix", ["", '"113/05/31","100","102","98"\n', '"非預期內容"\n'])
def test_cp950_stock_day_unnumbered_exchange_footnotes(tmp_path, suffix):
    from scripts import prepare_twse_replay_inputs as importer
    raw = (
        '"113年05月 2002 中鋼 各日成交資訊"\n'
        '"日期","開盤價","最高價","最低價"\n'
        '"113/05/02","100","103","98"\n'
        '"說明:"\n'
        '"符號說明:+/-/X表示漲/跌/不比價"\n'
        '"註記欄位有**者，表示本商品為測試。"\n'
        '"當日統計資訊含一般、零股、盤後定價、鉅額交易"\n'
        '"ETF證券代號第六碼為K、M、S、C者"\n'
        '"權證證券代號可重複使用"\n' + suffix
    ).encode("cp950")
    url = "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?response=csv&date=20240501&stockNo=2002"
    if suffix:
        with pytest.raises(ValueError, match="unexpected content"):
            importer.normalize_reference(raw, symbol="2002", period="2024-05", source=url, kind="csv")
    else:
        normalized, meta = importer.normalize_reference(
            raw, symbol="2002", period="2024-05", source=url, kind="csv")
        assert len(json.loads(normalized)["data"]) == 1
        assert meta["raw_sha256"] == hashlib.sha256(raw).hexdigest()
