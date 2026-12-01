"""Offline reproducibility check for the pinned TSMC intraday archive and one reference month."""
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

ARCHIVE_SHA256 = '1c5096469616f42522e22e4993a5630c06b8221dbdc96dbc25c455a97d363ba7'


def evaluate(archive, official, month="2024-03"):
    target = datetime.strptime(month, "%Y-%m").date()
    if hashlib.sha256(archive.read_bytes()).hexdigest() != ARCHIVE_SHA256:
        raise ValueError('intraday archive checksum mismatch')
    source = json.loads(official.read_bytes())
    if (source['stat'] != 'OK' or '2330' not in source['title'].split()
            or source['date'] != target.strftime('%Y%m%d') or not source['data']):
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
                    *(float(row[k]) for k in ('Open', 'High', 'Low', 'Close', 'Volume'))))
    rejected = {}
    sessions = pending = trades = bar_count = 0
    totals = {key: Decimal(0) for key in ('0', '5', '10')}
    wins = dict.fromkeys(totals, 0)
    gross = Decimal(0)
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
        analyze('2330.TW', sample)  # validate every bar, including the last execution interval
        result = breakout_outcomes('2330.TW', sample)
        sessions += 1
        bar_count += len(sample)
        pending += result['pending_next_bar']
        for trade in result['trades']:
            trades += 1
            gross += Decimal(trade['gross_twd'])
            for key, value in {'0': trade['net_twd'], **trade['net_twd_by_slippage_bps_per_side']}.items():
                totals[key] += Decimal(value)
                wins[key] += int(Decimal(value) > 0)
    return dict(reference_sessions=len(source['data']), sessions=sessions, bars=bar_count,
                rejected=rejected, trades=trades, pending=pending, gross_twd=str(gross),
                net_twd={k: str(v) for k, v in totals.items()}, wins=wins)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('official', type=Path)
    parser.add_argument('--month', default='2024-03', help='reference year and month (YYYY-MM)')
    args = parser.parse_args()
    print(json.dumps(evaluate(args.archive, args.official, args.month), ensure_ascii=False, indent=2))
