"""Import and preflight local TWSE replay inputs; never downloads data."""
import argparse
import csv
import io
import hashlib
import json
import re
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from scripts.check_intraday_slippage import ARCHIVE_SHA256, inspect_sessions

FIELDS = ("日期", "開盤價", "最高價", "最低價")
HOSTS = {"www.twse.com.tw", "twse.com.tw"}
PATHS = {"/exchangeReport/STOCK_DAY", "/rwd/zh/afterTrading/STOCK_DAY"}
SOURCE_TYPES = ("json", "html", "table", "csv")
MAX_BATCH_REPORTS = 96   # 3 pinned stocks x 32 months (longer pre-registered windows)
MAX_REPORT_BYTES = 2 * 1024 * 1024
MONTH = re.compile(r"[0-9]{4}-(?:0[1-9]|1[0-2])\Z")
TITLE = re.compile(r"(?<![0-9])([0-9]{2,3})年\s*([0-9]{1,2})月\s+([0-9]{4})(?![0-9])")
NUMBER = re.compile(r"(?:[0-9]{1,12}|[0-9]{1,3}(?:,[0-9]{3}){1,3})(?:\.[0-9]{1,6})?\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")


def _month(value):
    if not MONTH.fullmatch(value):
        raise ValueError("expected YYYY-MM")
    return date.fromisoformat(value + "-01")


def _check_symbol(symbol):
    if symbol not in ARCHIVE_SHA256:
        raise ValueError("unsupported pinned archive symbol")


def _tuple(symbol, month):
    return month.year - 1911, month.month, symbol


def _identity(title, symbol, month):
    labels = TITLE.findall(title) if isinstance(title, str) else []
    found = {(int(year), int(m), code) for year, m, code in labels}
    if found != {_tuple(symbol, month)}:
        raise ValueError("TWSE report title has the wrong stock code or month")


def _source_url(url, symbol, month):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc not in HOSTS
            or parsed.path not in PATHS or parsed.fragment):
        raise ValueError("expected an HTTPS TWSE STOCK_DAY source URL")
    args = parse_qs(parsed.query, keep_blank_values=True)
    if args.get("stockNo") != [symbol] or len(args.get("date", ())) != 1:
        raise ValueError("source URL has the wrong code or no unique date")
    day = args["date"][0]
    if not re.fullmatch(r"[0-9]{8}", day):
        raise ValueError("expected a YYYYMMDD date in source URL")
    source_month = date.fromisoformat(f"{day[:4]}-{day[4:6]}-{day[6:]}").replace(day=1)
    if source_month != month:
        raise ValueError("source URL has the wrong month")


def _read_report(path):
    with path.open("rb") as stream:
        raw = stream.read(MAX_REPORT_BYTES + 1)
    if not raw or len(raw) > MAX_REPORT_BYTES:
        raise ValueError("empty or oversized monthly reference")
    return raw


def _price(value):
    if not isinstance(value, str) or not NUMBER.fullmatch(value.strip()):
        raise ValueError("invalid TWSE daily price")
    price = Decimal(value.strip().replace(",", ""))
    if price <= 0:
        raise ValueError("nonpositive TWSE daily price")
    return price


def _rows(fields, records, month):
    if not isinstance(fields, list) or any(fields.count(key) != 1 for key in FIELDS):
        raise ValueError("missing or repeated required TWSE columns")
    if not isinstance(records, list) or not 1 <= len(records) <= 31:
        raise ValueError("empty or invalid number of daily data rows")
    slots = [fields.index(key) for key in FIELDS]
    normalized = {}
    for row in records:
        if not isinstance(row, list) or len(row) <= max(slots):
            raise ValueError("incomplete daily data row")
        stamp, open_, high, low = (row[index] for index in slots)
        if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{2,3}/[0-9]{2}/[0-9]{2}", stamp.strip()):
            raise ValueError("invalid ROC daily date")
        roc, m, d = map(int, stamp.strip().split("/"))
        day = date(roc + 1911, m, d)
        if day.replace(day=1) != month or day in normalized:
            raise ValueError("duplicate or out-of-month TWSE day")
        o, h, l = map(_price, (open_, high, low))
        if not l <= o <= h:
            raise ValueError("daily open falls outside reported high/low")
        normalized[day] = [f"{roc:03d}/{m:02d}/{d:02d}", format(o, "f"), format(h, "f"), format(l, "f")]
    return [normalized[day] for day in sorted(normalized)]


def _json_report(raw, symbol, month):
    try:
        source = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("expected a TWSE JSON response, not an HTML error page") from exc
    if (not isinstance(source, dict) or source.get("stat") != "OK"
            or source.get("date") != month.strftime("%Y%m%d")):
        raise ValueError("wrong TWSE JSON status or month")
    _identity(source.get("title"), symbol, month)
    records = source.get("data")
    if "total" in source and (not isinstance(records, list) or source["total"] != len(records)):
        raise ValueError("TWSE total does not match the daily row count")
    return _rows(source.get("fields"), records, month)


class _Tables(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.ignore = 0
        self.rows = None
        self.row = None
        self.cell = None
        self.tables = []
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.ignore += 1
        if self.ignore:
            return
        if tag == "table":
            self.depth += 1
            if self.depth == 1:
                self.rows = []
        if self.depth != 1:
            return
        if tag == "tr":
            self.row = []
        elif tag in {"td", "th"} and self.row is not None:
            self.cell = []

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.ignore:
            self.ignore -= 1
            return
        if self.ignore:
            return
        if self.depth == 1:
            if tag in {"td", "th"} and self.cell is not None:
                self.row.append(" ".join("".join(self.cell).split()))
                self.cell = None
            elif tag == "tr" and self.row is not None:
                self.rows.append(self.row)
                self.row = None
            elif tag == "table":
                self.tables.append(self.rows)
                self.row = self.cell = self.rows = None
        if tag == "table" and self.depth:
            self.depth -= 1

    def handle_data(self, text):
        if self.ignore:
            return
        if text.strip():
            self.text.append(text.strip())
        if self.depth == 1 and self.cell is not None:
            self.cell.append(text)


def _table_rows(raw, kind, symbol, month):
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("expected UTF-8 TWSE report") from exc
    if kind == "html":
        parser = _Tables()
        parser.feed(text)
        parser.close()
        _identity(" ".join(parser.text), symbol, month)
        tables = parser.tables
    else:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if len(lines) < 3:
            raise ValueError("expected title, column headings and daily rows")
        _identity(lines[0], symbol, month)
        separator = "\t" if "\t" in lines[1] else "|"
        tables = [[[cell.strip() for cell in line.strip("|").split(separator)]
                   for line in lines[1:] if not re.fullmatch(r"[-:\s|]+", line)]]
    candidates = [(row, table[i + 1:]) for table in tables for i, row in enumerate(table)
                  if all(field in row for field in FIELDS)]
    if len(candidates) != 1:
        raise ValueError("expected exactly one TWSE daily-price table")
    return _rows(*candidates[0], month)


def _csv_records(raw):
    for encoding in ("utf-8-sig", "cp950"):
        try:
            value = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("expected UTF-8 or CP950 TWSE CSV")
    try:
        records = [[cell.strip() for cell in row] for row in csv.reader(io.StringIO(value), strict=True)]
    except csv.Error as exc:
        raise ValueError("malformed TWSE CSV") from exc
    records = [row for row in records if any(row)]
    if len(records) < 3 or sum(bool(cell) for cell in records[0]) != 1:
        raise ValueError("expected a TWSE CSV title, header and daily data")
    return next(cell for cell in records[0] if cell), records[1], records[2:]


def csv_reference_identity(raw):
    """Find the stock and YYYY-MM from the CSV's title, never its filename."""
    title, _, _ = _csv_records(raw)
    matches = TITLE.findall(title)
    if len(matches) != 1:
        raise ValueError("expected one stock and month in the TWSE CSV title")
    roc, month, symbol = matches[0]
    _check_symbol(symbol)
    period = f"{int(roc) + 1911:04d}-{int(month):02d}"
    _month(period)
    return symbol, period


_STOCK_DAY_NOTE_PREFIXES = (
    "符號說明:+/-/X表示漲/跌/不比價",
    "註記欄位有**者，表示",
    "當日統計資訊含一般、零股、盤後定價、鉅額交易",
    "ETF證券代號第六碼為K、M、S、C者",
    "權證證券代號可重複使用",
)


def _csv_report(raw, symbol, month):
    title, fields, rows = _csv_records(raw)
    _identity(title, symbol, month)
    days = []
    footer = False
    for row in rows:
        first = next(cell for cell in row if cell)
        if sum(bool(cell) for cell in row) == 1:
            if first.startswith(("說明", "備註", "註：", "註:")):
                footer = True
                continue
            if footer and (re.match(r"[0-9]{1,2}[.、．)]\s*\D", first)
                           or first.startswith(_STOCK_DAY_NOTE_PREFIXES)):
                continue
        if footer:
            raise ValueError("unexpected content after TWSE CSV footnotes")
        days.append(row)
    return _rows(fields, days, month)


def _bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _archive_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _paths(root, symbol, month):
    stem = f"{symbol}-{month:%Y-%m}"
    return root / (stem + ".json"), root / (stem + ".provenance.json")


def _validate_reference_request(symbol, period, source, kind):
    _check_symbol(symbol)
    month = _month(period)
    _source_url(source, symbol, month)
    if kind not in SOURCE_TYPES:
        raise ValueError("unsupported reference format")
    return month


def normalize_reference(raw, *, symbol, period, source, kind):
    """Return deterministic normalized bytes and provenance from a single snapshot."""
    month = _validate_reference_request(symbol, period, source, kind)
    if not raw or len(raw) > MAX_REPORT_BYTES:
        raise ValueError("empty or oversized monthly reference")
    if kind == "json":
        rows = _json_report(raw, symbol, month)
    elif kind == "csv":
        rows = _csv_report(raw, symbol, month)
    else:
        rows = _table_rows(raw, kind, symbol, month)
    roc, m, _ = _tuple(symbol, month)
    converted = _bytes({
        "stat": "OK", "date": month.strftime("%Y%m%d"), "title": f"{roc}年{m:02d}月 {symbol} 各日成交資訊",
        "fields": FIELDS, "data": rows, "total": len(rows),
    })
    manifest = {
        "schema_version": 1, "symbol": symbol, "period": period, "source_url": source,
        "source_format": kind, "raw_sha256": _hash(raw), "reference_sha256": _hash(converted),
        "rows": len(rows),
    }
    return converted, manifest


def _plan_reference(input_path, root, *, symbol, period, source, kind):
    _validate_reference_request(symbol, period, source, kind)
    converted, manifest = normalize_reference(_read_report(input_path), symbol=symbol,
                                              period=period, source=source, kind=kind)
    ref, sidecar = _paths(root, symbol, _month(period))
    return [(ref, converted), (sidecar, _bytes(manifest))], manifest


def _write_references(root, targets):
    for path, content in targets:
        if path.is_symlink():
            raise ValueError(f"refusing symlink target: {path.name}")
        if path.exists() and _read_report(path) != content:
            raise ValueError(f"refusing to overwrite different file: {path.name}")
    root.mkdir(parents=True, exist_ok=True)
    for path, content in targets:
        if not path.exists():
            with path.open("xb") as stream:
                stream.write(content)


def import_reference(input_path, root, *, symbol, period, source, kind):
    """Import validated local bytes and record the exact input/output digests."""
    targets, manifest = _plan_reference(input_path, root, symbol=symbol, period=period,
                                        source=source, kind=kind)
    _write_references(root, targets)
    return manifest


def parse_batch_manifest(raw):
    """Parse the bounded batch input format without opening the named files."""
    if not raw or len(raw) > MAX_REPORT_BYTES:
        raise ValueError("empty or oversized batch manifest")
    entries = json.loads(raw)
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_BATCH_REPORTS:
        raise ValueError(f"expected a JSON list with 1 to {MAX_BATCH_REPORTS} reports")
    seen = set()
    for number, entry in enumerate(entries, 1):
        try:
            if (not isinstance(entry, dict)
                    or entry.keys() != {"file", "symbol", "period", "source_url", "format"}
                    or any(not isinstance(value, str) for value in entry.values())):
                raise ValueError("expected string fields file, symbol, period, source_url and format")
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", entry["file"]):
                raise ValueError("report file must be a simple filename beside the batch manifest")
            key = (entry["symbol"], entry["period"])
            if key in seen:
                raise ValueError("duplicate stock/month")
            seen.add(key)
            _validate_reference_request(*key, entry["source_url"], entry["format"])
        except ValueError as exc:
            raise ValueError(f"batch entry {number}: {exc}") from exc
    return entries


def import_batch(manifest_path, root):
    """Validate every explicitly named input and output conflict before writing."""
    entries = parse_batch_manifest(_read_report(manifest_path))
    refs = []
    targets = []
    for number, entry in enumerate(entries, 1):
        path = manifest_path.parent / entry["file"]
        try:
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"expected a local regular report file: {path.name}")
            outputs, ref = _plan_reference(path, root, symbol=entry["symbol"], period=entry["period"],
                                           source=entry["source_url"], kind=entry["format"])
            refs.append(ref)
            targets.extend(outputs)
        except (OSError, ValueError) as exc:
            raise ValueError(f"batch entry {number}: {exc}") from exc
    _write_references(root, targets)
    return {"imported": len(refs), "references": refs}


def _provenance(path, raw, symbol, month, count):
    if not path.exists():
        return "not_recorded"
    try:
        m = json.loads(_read_report(path))
        if (not isinstance(m, dict) or m.get("schema_version") != 1 or m.get("symbol") != symbol
                or m.get("period") != month.strftime("%Y-%m") or m.get("rows") != count
                or m.get("reference_sha256") != _hash(raw) or m.get("source_format") not in SOURCE_TYPES
                or not SHA256.fullmatch(m.get("raw_sha256", ""))):
            return "invalid"
        _source_url(m.get("source_url", ""), symbol, month)
        return "recorded_hash_matches"
    except (ValueError, OSError, TypeError):
        return "invalid"


def preflight(root, symbols, periods, *, min_common_sessions=25, require_provenance=False):
    """Inspect every requested stock/month and report blockers together."""
    if not symbols or len(set(symbols)) != len(symbols):
        raise ValueError("choose distinct pinned archive symbols")
    if type(min_common_sessions) is not int or min_common_sessions < 1:
        raise ValueError("minimum common sessions must be positive")
    if not periods:
        raise ValueError("choose consecutive reference months")
    months = [_month(value) for value in periods]
    offsets = [day.year * 12 + day.month for day in months]
    if any(b != a + 1 for a, b in zip(offsets, offsets[1:])):
        raise ValueError("choose consecutive ascending reference months")
    blockers = []
    warnings = []
    panel = {}
    valid_days = {}
    for symbol in sorted(symbols):
        _check_symbol(symbol)
        archive = root / f"{symbol}.csv"
        archive_status = "missing"
        if archive.exists():
            try:
                archive_status = "verified" if _archive_hash(archive) == ARCHIVE_SHA256[symbol] else "checksum_mismatch"
            except OSError:
                archive_status = "unreadable"
        if archive_status != "verified":
            blockers.append({"symbol": symbol, "file": archive.name, "issue": archive_status})
        by_month = {}
        days = set()
        for month in months:
            ref, sidecar = _paths(root, symbol, month)
            check = {"file": ref.name, "status": "missing"}
            by_month[month.strftime("%Y-%m")] = check
            if not ref.is_file():
                blockers.append({"symbol": symbol, "file": ref.name, "issue": "missing_reference"})
                continue
            try:
                raw = _read_report(ref)
                rows = _json_report(raw, symbol, month)
            except (OSError, ValueError, TypeError) as exc:
                check.update(status="invalid", reason=str(exc))
                blockers.append({"symbol": symbol, "file": ref.name, "issue": "invalid_reference"})
                continue
            provenance = _provenance(sidecar, raw, symbol, month, len(rows))
            check.update(status="valid", daily_rows=len(rows), provenance=provenance)
            if provenance == "invalid" or (require_provenance and provenance == "not_recorded"):
                blockers.append({"symbol": symbol, "file": sidecar.name, "issue": "provenance_" + provenance})
            elif provenance == "not_recorded":
                warnings.append({"symbol": symbol, "file": sidecar.name, "issue": "provenance_not_recorded"})
            if archive_status == "verified":
                try:
                    coverage = inspect_sessions(archive, ref, month.strftime("%Y-%m"), symbol)
                    days.update(coverage.accepted)
                    check.update(
                        accepted_sessions=len(coverage.accepted),
                        rejected_sessions=coverage.rejected,
                        intraday_without_reference=coverage.intraday_without_reference,
                        reference_without_intraday=coverage.reference_without_intraday,
                    )
                    if coverage.intraday_without_reference:
                        check["status"] = "incomplete_reference"
                        blockers.append({"symbol": symbol, "file": ref.name,
                                         "issue": "intraday_dates_missing_from_reference",
                                         "dates": coverage.intraday_without_reference})
                except (OSError, ValueError, TypeError, KeyError, ArithmeticError) as exc:
                    check.update(status="replay_validation_failed", reason=str(exc))
                    blockers.append({"symbol": symbol, "file": ref.name, "issue": "replay_validation_failed"})
        panel[symbol] = {"archive": archive_status, "months": by_month}
        valid_days[symbol] = days
    common = set.intersection(*valid_days.values())
    if len(common) < min_common_sessions:
        blockers.append({"issue": "insufficient_common_sessions", "have": len(common), "need": min_common_sessions})
    return {
        "scope": "twse_replay_input_preflight", "tradable": False,
        "ready_for_replay": not blockers, "symbols": panel,
        "common_dates_taipei": [day.isoformat() for day in sorted(common)],
        "blockers": blockers, "warnings": warnings,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    inp = sub.add_parser("import", help="convert a local monthly report")
    inp.add_argument("report", type=Path)
    inp.add_argument("output", type=Path)
    inp.add_argument("--symbol", required=True, choices=sorted(ARCHIVE_SHA256))
    inp.add_argument("--month", required=True)
    inp.add_argument("--source-url", required=True)
    inp.add_argument("--format", required=True, choices=SOURCE_TYPES)
    batch = sub.add_parser("import-batch", help="validate and import a local report manifest")
    batch.add_argument("manifest", type=Path)
    batch.add_argument("output", type=Path)
    audit = sub.add_parser("preflight", help="check the complete stock/month matrix")
    audit.add_argument("inputs", type=Path)
    audit.add_argument("--symbols", nargs="+", choices=sorted(ARCHIVE_SHA256), required=True)
    audit.add_argument("--months", nargs="+", required=True)
    audit.add_argument("--min-common-sessions", type=int, default=25)
    audit.add_argument("--require-provenance", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "import":
            result = import_reference(args.report, args.output, symbol=args.symbol, period=args.month,
                                      source=args.source_url, kind=args.format)
        elif args.command == "import-batch":
            result = import_batch(args.manifest, args.output)
        else:
            result = preflight(args.inputs, args.symbols, args.months,
                               min_common_sessions=args.min_common_sessions,
                               require_provenance=args.require_provenance)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 2 if args.command == "preflight" and not result["ready_for_replay"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
