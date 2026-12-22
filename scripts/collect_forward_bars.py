"""Day Trader v2 forward validation: collect 5-minute bars and TWSE daily reports, append-only.

Pre-registered in docs/DAY_TRADER_INTEGRATION.md ("v2 forward validation"). Research only: no
database, secrets, orders or LINE. Writes into a checkout of the data branch:

  originals/yfinance/<retrieved>/<code>.csv   every download exactly as received
  originals/twse/<code>/<YYYYMM>-<sha12>.json   every distinct TWSE STOCK_DAY report
  bars/<code>/<YYYY-MM-DD>.csv                one file per completed session, never rewritten
  manifest.jsonl                              one line per stored file or conflict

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
from datetime import datetime, time as clock_time
from pathlib import Path
from urllib.request import Request, urlopen

SYMBOLS = ('2002', '2303', '2330')
SOURCE = 'yfinance'
INTERVAL = '5m'
PERIOD = '7d'                    # Late GitHub crons still catch every session of the last week.
SESSION_DONE = clock_time(14, 0)  # Today's bars count only once the session (13:30) is over.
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


def store_session(root, code, day, rows, meta, manifest):
    """Write bars/<code>/<day>.csv once. Returns 'stored', 'same' or 'conflict'."""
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


def store_twse(root, code, month, raw, meta, manifest):
    digest = sha256(raw)
    target = root / 'originals' / 'twse' / code / f'{month}-{digest[:12]}.json'
    if target.exists():
        return 'same'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    manifest.append({'kind': 'twse_report', 'symbol': code, 'month': month, 'sha256': digest, **meta})
    return 'stored'


def download_bars(code):  # pragma: no cover - network
    import yfinance as yf
    frame = yf.Ticker(code + '.TW').history(period=PERIOD, interval=INTERVAL, auto_adjust=False,
                                            actions=False, prepost=False)
    raw = frame.to_csv().encode()
    frame = frame.tz_convert('Asia/Taipei')
    rows = [{'Datetime': when.to_pydatetime(), 'Open': r['Open'], 'High': r['High'], 'Low': r['Low'],
             'Close': r['Close'], 'Volume': int(r['Volume'])} for when, r in frame.iterrows()]
    return raw, rows


def download_twse(code, now):  # pragma: no cover - network
    url = TWSE_URL.format(day=now.strftime('%Y%m01'), code=code)
    with urlopen(Request(url, headers={'User-Agent': 'Mozilla/5.0 (research evidence fetch)'}),
                 timeout=60) as reply:
        raw = reply.read(MAX_TWSE_BYTES + 1)
    if not raw or len(raw) > MAX_TWSE_BYTES:
        raise ValueError('empty or oversized TWSE report')
    return raw


def collect(root, now, *, bars=download_bars, twse=download_twse, pause=time.sleep):
    root = Path(root)
    manifest, counts = [], {'stored': 0, 'same': 0, 'conflict': 0, 'twse_stored': 0, 'errors': 0}
    retrieved = now.strftime('%Y%m%dT%H%M%S%z')
    meta = {'source': SOURCE, 'interval': INTERVAL, 'retrieved_at': now.isoformat(),
            'collector': os.environ.get('GITHUB_SHA', 'local')}
    for code in SYMBOLS:
        try:
            raw, rows = bars(code)
        except Exception:
            counts['errors'] += 1
            continue
        original = root / 'originals' / 'yfinance' / retrieved / f'{code}.csv'
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_bytes(raw)
        manifest.append({'kind': 'original', 'symbol': code, 'path': str(original.relative_to(root)),
                         'sha256': sha256(raw), **meta})
        for day, session_rows in split_sessions(rows, now).items():
            counts[store_session(root, code, day, session_rows, meta, manifest)] += 1
        try:
            pause(3.5)   # TWSE blocks clients that ask faster than about one report every 3 s.
            counts['twse_stored'] += store_twse(root, code, now.strftime('%Y%m'), twse(code, now),
                                                {'retrieved_at': now.isoformat()}, manifest) == 'stored'
        except Exception:
            counts['errors'] += 1
    if manifest:
        with open(root / 'manifest.jsonl', 'a', encoding='utf-8') as handle:
            for line in manifest:
                handle.write(json.dumps(line, sort_keys=True) + '\n')
    return counts


def main(argv=None):  # pragma: no cover - entry point
    from app.services.freshness import TAIPEI
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('data_dir')
    parser.add_argument('--now')
    args = parser.parse_args(argv)
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(TAIPEI)
    counts = collect(args.data_dir, now)
    print(json.dumps({'stage': 'forward_bars', **counts}, sort_keys=True), flush=True)
    return 0 if counts['errors'] < len(SYMBOLS) * 2 else 1


if __name__ == '__main__':  # pragma: no cover
    raise SystemExit(main())
