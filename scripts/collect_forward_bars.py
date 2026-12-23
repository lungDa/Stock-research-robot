"""Day Trader v2 forward validation: collect 5-minute bars and TWSE daily reports, append-only.

Pre-registered in docs/DAY_TRADER_INTEGRATION.md ("v2 forward validation"). Research only: no
database, secrets, orders or LINE. Writes into a checkout of the data branch:

  originals/yfinance/<retrieved>/<code>.csv   every download exactly as received
  originals/twse/<code>/<YYYYMM>-<sha12>.json   every distinct TWSE STOCK_DAY report
  bars/<code>/<YYYY-MM-DD>.csv                one file per complete session, never rewritten
  manifests/<retrieved>.jsonl                 one new file per run (nothing is ever appended to)

A session already stored is never overwritten: a later download that differs is recorded as a
conflict and the first copy stays (no source shopping, no silent repair). The log line holds
counts only.

Usage: python -m scripts.collect_forward_bars <data-dir> [--now ISO]
"""
import argparse
import hashlib
import io
import json
import os
import time
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path
from urllib.request import Request, urlopen

SYMBOLS = ('2002', '2303', '2330')
SOURCE = 'yfinance'
INTERVAL = '5m'
PERIOD = '7d'                    # Late GitHub crons still catch every session of the last week.
SESSION_DONE = clock_time(14, 0)  # Today's bars count only once the session (13:30) is over.
# A complete session has every 5-minute bar from 09:00 to 13:20 (Yahoo's last bar is 13:20 or
# 13:25; the pinned archive's March 2026 sessions all have 53 or 54). Anything less is not
# stored, so a later complete download can still be the first copy.
FIRST_BAR = clock_time(9, 0)
LAST_REQUIRED_BAR = clock_time(13, 20)
LAST_ALLOWED_BAR = clock_time(13, 25)
FIELDS = ('Datetime', 'Open', 'High', 'Low', 'Close', 'Volume')
TWSE_URL = ('https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY'
            '?date={day}&stockNo={code}&response=json')
MAX_TWSE_BYTES = 2 * 1024 * 1024


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def session_csv(frame_rows):
    """Normalized CSV bytes for one session: Taipei timestamps, raw (unadjusted) prices."""
    out = io.StringIO()
    out.write(','.join(FIELDS) + '\n')
    for row in frame_rows:
        out.write(','.join(str(row[f]) for f in FIELDS) + '\n')
    return out.getvalue().encode()


def split_sessions(rows, now):
    """rows: dicts with a tz-aware 'Datetime' (Taipei) -> {date: [rows]} for completed sessions."""
    sessions = {}
    for row in rows:
        when = row['Datetime']
        day = when.date()
        if day > now.date() or (day == now.date() and now.time() < SESSION_DONE):
            continue   # Session not finished yet: a partial day must never be stored.
        sessions.setdefault(day, []).append(row)
    return {day: sorted(rs, key=lambda r: r['Datetime']) for day, rs in sessions.items()}


def complete(rows):
    """True when the session has exactly the 5-minute grid 09:00..13:20 (13:25 optional),
    no duplicates and finite prices."""
    import math
    times = [r['Datetime'].time() for r in rows]
    if len(set(times)) != len(times):
        return False
    if any(not all(isinstance(r[f], (int, float)) and math.isfinite(r[f]) for f in FIELDS[1:]) for r in rows):
        return False
    grid, minute = [], FIRST_BAR.hour * 60
    while minute <= LAST_REQUIRED_BAR.hour * 60 + LAST_REQUIRED_BAR.minute:
        grid.append(clock_time(minute // 60, minute % 60))
        minute += 5
    extra = set(times) - set(grid)
    return set(grid) <= set(times) and extra <= {LAST_ALLOWED_BAR}


def store_session(root, code, day, rows, meta, manifest):
    """Write bars/<code>/<day>.csv once. Returns 'stored', 'same', 'conflict' or 'incomplete'."""
    if not complete(rows):
        manifest.append({'kind': 'incomplete', 'symbol': code, 'date': day.isoformat(),
                         'rows': len(rows), **meta})
        return 'incomplete'
    target = root / 'bars' / code / f'{day.isoformat()}.csv'
    data = session_csv([{**r, 'Datetime': r['Datetime'].isoformat()} for r in rows])
    digest = sha256(data)
    if target.exists():
        if sha256(target.read_bytes()) == digest:
            return 'same'
        manifest.append({'kind': 'conflict', 'symbol': code, 'date': day.isoformat(),
                         'kept_sha256': sha256(target.read_bytes()), 'new_sha256': digest, **meta})
        return 'conflict'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    manifest.append({'kind': 'bars', 'symbol': code, 'date': day.isoformat(), 'rows': len(rows),
                     'sha256': digest, **meta})
    return 'stored'


def valid_twse(raw, code, month):
    """A usable STOCK_DAY report: JSON, stat OK, about this stock, rows from this month."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(payload, dict) or payload.get('stat') != 'OK' or code not in str(payload.get('title', '')):
        return False
    year, mon = int(month[:4]) - 1911, int(month[4:])
    rows = payload.get('data') or []
    return bool(rows) and all(str(r[0]).startswith(f'{year}/{mon:02d}/') for r in rows if r)


def store_twse(root, code, month, raw, meta, manifest):
    """Bytes stored once per distinct report; every retrieval is logged, so the governing
    report (the last one retrieved after the month ended) can always be audited."""
    digest = sha256(raw)
    target = root / 'originals' / 'twse' / code / f'{month}-{digest[:12]}.json'
    new = not target.exists()
    if new:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    manifest.append({'kind': 'twse_report', 'symbol': code, 'month': month, 'sha256': digest,
                     'path': str(target.relative_to(root)), 'new': new, **meta})
    return 'stored' if new else 'same'


def download_bars(code):  # pragma: no cover - network
    import yfinance as yf
    frame = yf.Ticker(code + '.TW').history(period=PERIOD, interval=INTERVAL, auto_adjust=False,
                                            actions=False, prepost=False)
    raw = frame.to_csv().encode()
    if frame.index.tz is None:
        return raw, []   # Cannot place the bars in time: keep the original, store no session.
    frame = frame.tz_convert('Asia/Taipei')
    rows = []
    for when, r in frame.iterrows():
        values = [r['Open'], r['High'], r['Low'], r['Close'], r['Volume']]
        if any(v != v for v in values):   # NaN: the session will fail the completeness check.
            continue
        rows.append({'Datetime': when.to_pydatetime(), 'Open': float(r['Open']), 'High': float(r['High']),
                     'Low': float(r['Low']), 'Close': float(r['Close']), 'Volume': int(r['Volume'])})
    return raw, rows


def report_months(now):
    """This month, plus last month during the first 10 days (a missed month-end run is
    recovered; the governing report for a month is the last one retrieved after it ended)."""
    months = [now.strftime('%Y%m')]
    if now.day <= 10:
        last = (now.replace(day=1) - timedelta(days=1))
        months.append(last.strftime('%Y%m'))
    return months


def download_twse(code, month):  # pragma: no cover - network
    url = TWSE_URL.format(day=month + '01', code=code)
    with urlopen(Request(url, headers={'User-Agent': 'Mozilla/5.0 (research evidence fetch)'}),
                 timeout=60) as reply:
        raw = reply.read(MAX_TWSE_BYTES + 1)
    if not raw or len(raw) > MAX_TWSE_BYTES:
        raise ValueError('empty or oversized TWSE report')
    return raw


def collect(root, now, *, bars=download_bars, twse=download_twse, pause=time.sleep):
    root = Path(root)
    manifest = []
    counts = {'downloads': 0, 'stored': 0, 'same': 0, 'conflict': 0, 'incomplete': 0,
              'twse_stored': 0, 'errors': 0}
    retrieved = now.strftime('%Y%m%dT%H%M%S%z')
    meta = {'source': SOURCE, 'interval': INTERVAL, 'retrieved_at': now.isoformat(),
            'collector': os.environ.get('GITHUB_SHA', 'local')}
    for code in SYMBOLS:
        try:
            raw, rows = bars(code)
            counts['downloads'] += bool(rows)   # Empty or unplaceable bars are not a download.
        except Exception:
            counts['errors'] += 1
            raw = rows = None
        if raw is not None:
            original = root / 'originals' / 'yfinance' / retrieved / f'{code}.csv'
            original.parent.mkdir(parents=True, exist_ok=True)
            original.write_bytes(raw)
            manifest.append({'kind': 'original', 'symbol': code, 'path': str(original.relative_to(root)),
                             'sha256': sha256(raw), **meta})
            for day, session_rows in split_sessions(rows, now).items():
                counts[store_session(root, code, day, session_rows, meta, manifest)] += 1
        for month in report_months(now):   # TWSE reports are fetched even if Yahoo failed.
            try:
                pause(3.5)   # TWSE blocks clients that ask faster than about one report every 3 s.
                raw_report = twse(code, month)
                if not valid_twse(raw_report, code, month):
                    counts['errors'] += 1
                    continue
                counts['twse_stored'] += store_twse(root, code, month, raw_report,
                                                    {'retrieved_at': now.isoformat()}, manifest) == 'stored'
            except Exception:
                counts['errors'] += 1
    if manifest:
        target = root / 'manifests' / f'{retrieved}.jsonl'
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, 'x', encoding='utf-8') as handle:   # A new file every run, never appended.
            for line in manifest:
                handle.write(json.dumps(line, sort_keys=True) + '\n')
    return counts


def main(argv=None):  # pragma: no cover - entry point
    from app.services.freshness import TAIPEI
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('data_dir')
    parser.add_argument('--now')
    parser.add_argument('--result', help='write the counts here (the workflow fails on 0 downloads '
                                         'only after the TWSE reports are pushed)')
    args = parser.parse_args(argv)
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(TAIPEI)
    counts = collect(args.data_dir, now)
    print(json.dumps({'stage': 'forward_bars', **counts}, sort_keys=True), flush=True)
    if args.result:
        Path(args.result).write_text(json.dumps(counts))
    return 0


if __name__ == '__main__':  # pragma: no cover
    raise SystemExit(main())
