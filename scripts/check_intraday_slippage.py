"""Offline reproducibility check for a pinned intraday stock archive and one reference month."""
import argparse
import csv
import hashlib
import json
from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from app.day_trader.replay import breakout_outcomes
from app.day_trader.signals import Bar, analyze
from app.services.freshness import TAIPEI

ARCHIVE_SHA256 = {
    '2002': 'c41299eb8864eec5a2cf50e5ac474159025fff28fec832b94003ad3f334088a2',
    '2330': '1c5096469616f42522e22e4993a5630c06b8221dbdc96dbc25c455a97d363ba7',
    '2303': '659747466b9235be7509241ce135d70574bc8f7f2207d472e33c31ea351d6fe6',
}


def archive_price(raw):
    value = float(raw)
    cents = round(value, 2)
    # Some archives serialize float32 quotes such as 49.04999923706055.
    return cents if abs(value - cents) <= 0.00001 else value


def validated_sessions(archive, official, month="2024-03", symbol="2330"):
    """Read only pinned archives and sessions passing TWSE daily-reference checks."""
    if symbol not in ARCHIVE_SHA256:
        raise ValueError('unsupported archive symbol')
    target = datetime.strptime(month, "%Y-%m").date()
    if hashlib.sha256(archive.read_bytes()).hexdigest() != ARCHIVE_SHA256[symbol]:
        raise ValueError('intraday archive checksum mismatch')
    try:
        source = json.loads(official.read_bytes())
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("incorrect TWSE daily reference: expected JSON, not an HTML or error page") from exc
    if (not isinstance(source, dict) or source.get('stat') != 'OK'
            or not isinstance(source.get('title'), str) or symbol not in source['title'].split()
            or source.get('date') != target.strftime('%Y%m%d') or not source.get('data')):
        raise ValueError('incorrect TWSE daily reference')
    days = defaultdict(list)
    with archive.open(newline='') as stream:
        for row in csv.DictReader(stream):
            stamp = datetime.fromisoformat(row['Datetime'])
            if stamp.utcoffset() is None:
                raise ValueError('timezone missing')
            start = stamp.astimezone(TAIPEI)
            if (start.year, start.month) == (target.year, target.month):
                days[start.date()].append(Bar(start + timedelta(minutes=5),
                    *(archive_price(row[k]) for k in ('Open', 'High', 'Low', 'Close')), float(row['Volume'])))
    accepted = {}
    rejected = {}
    seen = set()
    for record in source['data']:
        fields = dict(zip(source['fields'], record))
        year, month, day = map(int, fields['日期'].split('/'))
        start = datetime.combine(datetime(year + 1911, month, day).date(), time(9), TAIPEI)
        if start.date().replace(day=1) != target or start.date() in seen:
            raise ValueError('duplicate or out-of-month TWSE session')
        seen.add(start.date())
        rows = days.get(start.date(), [])
        expected = [start + timedelta(minutes=5*i) for i in range(1, 54)]
        sample = [bar for bar in rows if start < bar.timestamp <= expected[-1]]
        if [bar.timestamp for bar in sample] != expected:
            rejected[str(start.date())] = 'missing or duplicate five-minute interval'
            continue
        reference = [float(fields[k].replace(',', '')) for k in ('開盤價', '最低價', '最高價')]
        if (sample[0].open != reference[0] or min(b.low for b in sample) < reference[1]
                or max(b.high for b in sample) > reference[2]):
            rejected[str(start.date())] = 'daily OHLC discrepancy'
            continue
        sample = sample[1:]  # archive frequently omits volume on the opening bar
        if any(b.volume <= 0 for b in sample):
            rejected[str(start.date())] = 'nonpositive intraday volume'
            continue
        analyze(symbol + '.TW', sample)  # validate every bar, including the last execution interval
        accepted[start.date()] = sample
    return accepted, rejected, len(source['data'])


def evaluate(archive, official, month="2024-03", symbol="2330", *, daily=False, include_intervals=False):
    samples, rejected, reference_count = validated_sessions(archive, official, month, symbol)
    accepted = {}
    sessions = pending = trades = bar_count = 0
    totals = {key: Decimal(0) for key in ('0', '5', '10')}
    wins = dict.fromkeys(totals, 0)
    gross = Decimal(0)
    for day, sample in samples.items():
        result = breakout_outcomes(symbol + '.TW', sample)
        if daily and include_intervals:
            result['execution_intervals'] = [(bar.timestamp.isoformat(), bar.open, bar.close)
                                             for bar in sample[21:]]
        if daily:
            accepted[day.isoformat()] = result
        sessions += 1
        bar_count += len(sample)
        pending += result['pending_next_bar']
        for trade in result['trades']:
            trades += 1
            gross += Decimal(trade['gross_twd'])
            for key, value in {'0': trade['net_twd'], **trade['net_twd_by_slippage_bps_per_side']}.items():
                totals[key] += Decimal(value)
                wins[key] += int(Decimal(value) > 0)
    report = dict(reference_sessions=reference_count, sessions=sessions, bars=bar_count,
                rejected=rejected, trades=trades, pending=pending, gross_twd=str(gross),
                net_twd={k: str(v) for k, v in totals.items()}, wins=wins)
    if daily:
        report['accepted_days'] = accepted
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('official', type=Path)
    parser.add_argument('--month', default='2024-03', help='reference year and month (YYYY-MM)')
    parser.add_argument('--symbol', choices=sorted(ARCHIVE_SHA256), default='2330')
    parser.add_argument('--daily', action='store_true', help='include accepted sessions and simulated trades')
    args = parser.parse_args()
    print(json.dumps(evaluate(args.archive, args.official, args.month, args.symbol, daily=args.daily), ensure_ascii=False, indent=2))
