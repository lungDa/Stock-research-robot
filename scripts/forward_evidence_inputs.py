"""Turn the forward-validation data branch into the evidence pipeline's usual inputs.

Registered in docs/DAY_TRADER_INTEGRATION.md ("v2 forward validation"). The evaluator, signal,
exits, costs and gate are not touched: this only rebuilds what they already read.

  <out>/<code>.csv                 one archive per stock, the same columns as the pinned archive
                                   (Datetime,Open,High,Low,Close,Volume; bar START times, Taipei)
  <out>/originals/<code>-<YYYY-MM>.json   the governing TWSE STOCK_DAY report of each month
  <out>/originals/batch.json       input for prepare_twse_replay_inputs import-batch
  <out>/forward-inputs.json        what was used, with SHA-256 of every input and output

Selection rules (fixed at registration, applied mechanically):
- a session counts only if its file matches the FIRST 'bars' manifest entry for that stock and
  date; later differing downloads ('conflict') are ignored; a file without a matching entry, or
  an entry whose file is missing or changed, blocks the build;
- only sessions inside the cohort months are used; nothing earlier is ever added;
- each month's governing TWSE report is the LAST retrieval made on or after the first day of the
  next month (Taipei); a month without one is left out of the batch, so the existing preflight
  blocks it (never guessed);
- only manifest entries whose collection run started before the CUTOFF count: 00:00 Taipei on day 11 of the month
  after the last cohort month (the collector re-fetches the previous month on days 1-10), so the
  result is the same whenever it is run after the cutoff;
- every manifest file must be named after its entries' single retrieval time, every time must be
  timezone-aware and distinct between files, and each counted session file is re-checked (its
  own date, Taipei time, the exact 09:00..13:20 grid with an optional 13:25 bar, finite values,
  the manifest row count). Anything else stops the build. These integrity checks cover the whole
  branch, including runs after the cutoff: a damaged branch gives no evidence.
"""
import argparse
import csv
import hashlib
import io
import json
import math
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SYMBOLS = ('2002', '2303', '2330')
HEADER = 'Datetime,Open,High,Low,Close,Volume'
TWSE_SOURCE = 'https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?date={month}01&stockNo={code}&response=json'
TAIPEI = ZoneInfo('Asia/Taipei')
CUTOFF_DAY = 11
GRID = [time(9 + m // 60, m % 60) for m in range(0, 4 * 60 + 25, 5)]   # 09:00 .. 13:20
OPTIONAL_LAST = time(13, 25)


class ForwardDataError(ValueError):
    """The data branch does not match its own manifests: no evidence may be built from it."""


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def months_between(first, last):
    """'YYYY-MM' strings from first to last inclusive."""
    y, m = map(int, first.split('-'))
    out = []
    while f'{y:04d}-{m:02d}' <= last:
        out.append(f'{y:04d}-{m:02d}')
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def next_month_start(month):
    y, m = map(int, month.split('-'))
    return datetime(y + (m == 12), 1 if m == 12 else m + 1, 1, tzinfo=TAIPEI)


def cutoff_for(last_month):
    """Entries whose run started at or after this instant are ignored."""
    return next_month_start(last_month).replace(day=CUTOFF_DAY)


def snapshot_final(record):
    """True once the snapshot holds a run that started a full day after the cutoff: every run
    that started before the cutoff (15-minute job limit) has finished and pushed by then, and the
    branch is append-only, so nothing counted can still arrive."""
    latest = record['latest_retrieval']
    return latest is not None and datetime.fromisoformat(latest) >= (
        datetime.fromisoformat(record['cutoff']) + timedelta(days=1))


def instant(text):
    when = datetime.fromisoformat(text)
    if when.tzinfo is None:
        raise ForwardDataError(f'retrieval time without a timezone: {text}')
    return when


def read_manifests(root):
    """Every entry, oldest run first, each with its parsed retrieval time."""
    runs = []
    for path in (root / 'manifests').glob('*.jsonl'):
        entries = []
        for number, text in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            try:
                entries.append(json.loads(text))
            except ValueError as exc:
                raise ForwardDataError(f'{path.name}:{number} is not JSON') from exc
        times = {instant(e['retrieved_at']) for e in entries}
        if len(times) != 1:
            raise ForwardDataError(f'{path.name} is empty or mixes retrieval times')
        when = times.pop()
        if path.stem != when.strftime('%Y%m%dT%H%M%S%z'):
            raise ForwardDataError(f'{path.name} is not named after its retrieval time')
        runs.append((when, entries))
    runs.sort(key=lambda run: run[0])
    if len({when for when, _ in runs}) != len(runs):
        raise ForwardDataError('two manifest files share a retrieval time')
    return [(when, entry) for when, entries in runs for entry in entries]


def check_session(code, day, data, rows_expected):
    text = data.decode()
    if text.splitlines()[0] != HEADER:
        raise ForwardDataError(f'{code} {day} has an unexpected header')
    rows = list(csv.DictReader(io.StringIO(text)))
    times = []
    for row in rows:
        when = datetime.fromisoformat(row['Datetime'])
        if when.utcoffset() != timedelta(hours=8) or when.date().isoformat() != day:
            raise ForwardDataError(f'{code} {day} holds a bar from another day or timezone')
        values = [float(row[f]) for f in ('Open', 'High', 'Low', 'Close', 'Volume')]
        if not all(math.isfinite(v) for v in values):
            raise ForwardDataError(f'{code} {day} has a non-finite value')
        times.append(when.time().replace(tzinfo=None))
    if times not in (GRID, GRID + [OPTIONAL_LAST]) or len(rows) != rows_expected:
        raise ForwardDataError(f'{code} {day} is not one complete session')


def canonical_sessions(root, entries, cutoff):
    """{(code, 'YYYY-MM-DD'): bytes}: session files stored before cutoff, checked against their entry."""
    first = {}
    for when, entry in entries:
        if entry.get('kind') != 'bars':
            continue
        key = (entry['symbol'], entry['date'])
        if key in first:   # The collector writes one 'bars' entry per session, ever.
            raise ForwardDataError(f'{key[0]} {key[1]} has two bars entries')
        first[key] = (when, entry)
    files = {(p.parent.name, p.stem): p for p in (root / 'bars').glob('*/*.csv')}
    if set(files) != set(first):
        raise ForwardDataError('session files and manifest entries differ')
    sessions = {}
    for key, (when, entry) in first.items():
        if when >= cutoff:
            continue   # Stored after the cutoff: never part of this evaluation.
        data = files[key].read_bytes()
        if sha256(data) != entry['sha256']:
            raise ForwardDataError(f'{key[0]} {key[1]} does not match its manifest entry')
        check_session(*key, data, entry['rows'])
        sessions[key] = data
    return sessions


def governing_reports(root, entries, codes, months):
    """{(code, 'YYYY-MM'): bytes} = the last retrieval on or after the next month began."""
    chosen = {}
    for when, entry in entries:
        if entry.get('kind') != 'twse_report' or entry.get('symbol') not in codes:
            continue
        month = f"{entry['month'][:4]}-{entry['month'][4:]}"
        if month not in months or when < next_month_start(month):
            continue   # Fetched while the month was still running: not final.
        key = (entry['symbol'], month)
        if key in chosen and when == chosen[key][0]:
            raise ForwardDataError(f'two TWSE retrievals for {key[0]} {key[1]} at the same time')
        if key not in chosen or when > chosen[key][0]:
            chosen[key] = (when, entry)
    out = {}
    for key, (_, entry) in chosen.items():
        expected = f"originals/twse/{key[0]}/{entry['month']}-{entry['sha256'][:12]}.json"
        path = root / expected
        data = path.read_bytes() if entry['path'] == expected and path.is_file() else b''
        if sha256(data) != entry['sha256']:
            raise ForwardDataError(f'TWSE report for {key[0]} {key[1]} is missing or changed')
        out[key] = data
    return out


def build(data_dir, out_dir, first_month, last_month, codes=SYMBOLS):
    root, out = Path(data_dir), Path(out_dir)
    if out.exists() and any(out.iterdir()):
        raise ForwardDataError('the output directory must be empty')
    months = months_between(first_month, last_month)
    cutoff = cutoff_for(last_month)
    entries = read_manifests(root)
    sessions = canonical_sessions(root, entries, cutoff)
    reports = governing_reports(root, [(w, e) for w, e in entries if w < cutoff], set(codes), set(months))
    (out / 'originals').mkdir(parents=True)
    latest = max((when for when, _ in entries), default=None)
    record = {'schema_version': 1, 'cohort_months': months, 'cutoff': cutoff.isoformat(),
              'latest_retrieval': latest.isoformat() if latest else None,
              'archives': {}, 'reports': {}, 'missing_reports': []}
    for code in codes:
        days = sorted(day for c, day in sessions if c == code and day[:7] in months)
        lines = [HEADER]
        for day in days:
            lines.extend(sessions[(code, day)].decode().splitlines()[1:])
        archive = ('\n'.join(lines) + '\n').encode()
        (out / f'{code}.csv').write_bytes(archive)
        record['archives'][code] = {'sha256': sha256(archive), 'sessions': len(days)}
    batch = []
    for code in codes:
        for month in months:
            if (code, month) not in reports:
                record['missing_reports'].append(f'{code}-{month}')
                continue
            data = reports[(code, month)]
            name = f'{code}-{month}.json'
            (out / 'originals' / name).write_bytes(data)
            batch.append({'file': name, 'symbol': code, 'period': month, 'format': 'json',
                          'source_url': TWSE_SOURCE.format(month=month.replace('-', ''), code=code)})
            record['reports'][f'{code}-{month}'] = sha256(data)
    if batch:
        (out / 'originals' / 'batch.json').write_text(json.dumps(batch, ensure_ascii=False, indent=2))
    (out / 'forward-inputs.json').write_text(json.dumps(record, sort_keys=True, indent=2))
    return record


def main(argv=None):  # pragma: no cover - entry point
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('data_dir')
    parser.add_argument('out_dir')
    parser.add_argument('--first-month', required=True)
    parser.add_argument('--last-month', required=True)
    args = parser.parse_args(argv)
    record = build(args.data_dir, args.out_dir, args.first_month, args.last_month)
    print(json.dumps({code: v['sessions'] for code, v in record['archives'].items()}
                     | {'missing_reports': len(record['missing_reports'])}, sort_keys=True))
    return 0


if __name__ == '__main__':  # pragma: no cover
    raise SystemExit(main())
