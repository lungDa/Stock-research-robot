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
- each month's governing TWSE report is the LAST retrieval made after that month ended; a month
  without one is left out of the batch, so the existing preflight blocks it (never guessed).
"""
import argparse
import hashlib
import json
from datetime import date, datetime
from pathlib import Path

SYMBOLS = ('2002', '2303', '2330')
HEADER = 'Datetime,Open,High,Low,Close,Volume'
TWSE_SOURCE = 'https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?date={month}01&stockNo={code}&response=json'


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


def read_manifests(root):
    lines = []
    for path in sorted((root / 'manifests').glob('*.jsonl')):
        for number, text in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            try:
                lines.append(json.loads(text))
            except ValueError as exc:
                raise ForwardDataError(f'{path.name}:{number} is not JSON') from exc
    return lines


def canonical_sessions(root, manifests):
    """{(code, 'YYYY-MM-DD'): bytes} of every session file, checked against its first entry."""
    first = {}
    for entry in manifests:
        if entry.get('kind') == 'bars':
            first.setdefault((entry['symbol'], entry['date']), entry['sha256'])
    files = {(p.parent.name, p.stem): p for p in (root / 'bars').glob('*/*.csv')}
    if set(files) != set(first):
        raise ForwardDataError('session files and manifest entries differ')
    sessions = {}
    for key, path in files.items():
        data = path.read_bytes()
        if sha256(data) != first[key]:
            raise ForwardDataError(f'{key[0]} {key[1]} does not match its manifest entry')
        sessions[key] = data
    return sessions


def governing_reports(root, manifests, codes, months):
    """{(code, 'YYYY-MM'): (path, sha)} = last retrieval after the month ended."""
    chosen = {}
    for entry in manifests:
        if entry.get('kind') != 'twse_report' or entry.get('symbol') not in codes:
            continue
        month = f"{entry['month'][:4]}-{entry['month'][4:]}"
        if month not in months:
            continue
        y, m = map(int, month.split('-'))
        ended = date(y + (m == 12), 1 if m == 12 else m + 1, 1)
        if datetime.fromisoformat(entry['retrieved_at']).date() < ended:
            continue   # Fetched while the month was still running: not final.
        key = (entry['symbol'], month)
        if key not in chosen or entry['retrieved_at'] >= chosen[key]['retrieved_at']:
            chosen[key] = entry
    out = {}
    for key, entry in chosen.items():
        path = root / entry['path']
        if not path.is_file() or sha256(path.read_bytes()) != entry['sha256']:
            raise ForwardDataError(f'TWSE report for {key[0]} {key[1]} is missing or changed')
        out[key] = (path, entry['sha256'])
    return out


def build(data_dir, out_dir, first_month, last_month, codes=SYMBOLS):
    root, out = Path(data_dir), Path(out_dir)
    months = months_between(first_month, last_month)
    manifests = read_manifests(root)
    sessions = canonical_sessions(root, manifests)
    reports = governing_reports(root, manifests, set(codes), set(months))
    (out / 'originals').mkdir(parents=True, exist_ok=True)
    record = {'schema_version': 1, 'cohort_months': months, 'archives': {}, 'reports': {},
              'missing_reports': []}
    for code in codes:
        days = sorted(day for c, day in sessions if c == code and day[:7] in months)
        lines = [HEADER]
        for day in days:
            body = sessions[(code, day)].decode().splitlines()
            if body[0] != HEADER:
                raise ForwardDataError(f'{code} {day} has an unexpected header')
            lines.extend(body[1:])
        archive = ('\n'.join(lines) + '\n').encode()
        (out / f'{code}.csv').write_bytes(archive)
        record['archives'][code] = {'sha256': sha256(archive), 'sessions': len(days)}
    batch = []
    for code in codes:
        for month in months:
            if (code, month) not in reports:
                record['missing_reports'].append(f'{code}-{month}')
                continue
            path, digest = reports[(code, month)]
            name = f'{code}-{month}.json'
            (out / 'originals' / name).write_bytes(path.read_bytes())
            batch.append({'file': name, 'symbol': code, 'period': month, 'format': 'json',
                          'source_url': TWSE_SOURCE.format(month=month.replace('-', ''), code=code)})
            record['reports'][f'{code}-{month}'] = digest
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
