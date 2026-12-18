"""Download the pinned 5-minute archives and TWSE STOCK_DAY monthly reports.

Used only by the manual "Day Trader evidence" workflow. It writes the original
bytes plus a phase 12 batch manifest; scripts.prepare_twse_replay_inputs then
imports and verifies them, so nothing downloaded here is trusted by itself.
"""
import argparse
import hashlib
import json
from pathlib import Path
import time
from urllib.request import Request, urlopen

from scripts.check_intraday_slippage import ARCHIVE_SHA256
from scripts.prepare_twse_replay_inputs import MAX_BATCH_REPORTS, _month

ARCHIVE_URL = ("https://raw.githubusercontent.com/voidful/tw_stocker/"
               "facb2be933a312204f059428e4b7f6ed0a2aa822/data/{symbol}.csv")
TWSE_URL = ("https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY"
            "?date={day}&stockNo={symbol}&response=json")
MAX_BYTES = 32 * 1024 * 1024
PAUSE_SECONDS = 3.5   # TWSE blocks clients that ask faster than about one report every 3 s.


def _get(url, attempts=3):
    for attempt in range(attempts):
        try:
            req = Request(url, headers={"User-Agent": "Mozilla/5.0 (research evidence fetch)"})
            with urlopen(req, timeout=60) as response:
                raw = response.read(MAX_BYTES + 1)
            if not raw or len(raw) > MAX_BYTES:
                raise ValueError("empty or oversized response")
            return raw
        except Exception:
            if attempt == attempts - 1:
                raise
            time.sleep(10 * (attempt + 1))


def fetch(out, symbols, months):
    out.mkdir(parents=True, exist_ok=True)
    for symbol in symbols:
        raw = _get(ARCHIVE_URL.format(symbol=symbol))
        if hashlib.sha256(raw).hexdigest() != ARCHIVE_SHA256[symbol]:
            raise ValueError(f"pinned archive hash mismatch for {symbol}")
        (out / f"{symbol}.csv").write_bytes(raw)
    originals = out / "originals"
    originals.mkdir(exist_ok=True)
    manifest = []
    for symbol in symbols:
        for period in months:
            first = _month(period)
            url = TWSE_URL.format(day=first.strftime("%Y%m01"), symbol=symbol)
            name = f"{symbol}-{period}.json"
            (originals / name).write_bytes(_get(url))
            manifest.append({"file": name, "symbol": symbol, "period": period,
                             "source_url": url, "format": "json"})
            time.sleep(PAUSE_SECONDS)
    (originals / "batch.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--symbols", nargs="+", choices=sorted(ARCHIVE_SHA256), required=True)
    parser.add_argument("--months", nargs="+", required=True)
    args = parser.parse_args(argv)
    for period in args.months:
        _month(period)
    # Refuse before spending minutes downloading what the importer would reject.
    if len(set(args.months)) != len(args.months) or len(set(args.symbols)) != len(args.symbols):
        parser.error("duplicate month or symbol")
    if len(args.symbols) * len(args.months) > MAX_BATCH_REPORTS:
        parser.error(f"more than {MAX_BATCH_REPORTS} monthly reports requested")
    print(json.dumps({"reports": len(fetch(args.out, args.symbols, args.months))}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
