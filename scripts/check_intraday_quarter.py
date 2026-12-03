"""Compare the three pinned stock archives on common, validated trading days."""
import argparse
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from app.trading.fee_model import fee_breakdown
from scripts.check_intraday_slippage import ARCHIVE_SHA256, evaluate


def matched_baseline(days, common):
    """Average each matched signal and its prior same-clock non-breakout reference equally."""
    history = defaultdict(list)
    paired = []
    unmatched = 0
    for date in sorted(common):
        session = days[date]
        exits = {trade['exit_end'] for trade in session['trades']}
        for end, entry, close in session['execution_intervals']:
            slot = end.split('T')[1]
            buy = fee_breakdown(entry, session['shares'], 'BUY', 'STOCK')
            sell = fee_breakdown(close, session['shares'], 'SELL', 'STOCK')
            scale = Decimal(10000) / buy['gross']
            gross = (sell['gross'] - buy['gross']) * scale
            net = (sell['net_cash'] + buy['net_cash']) * scale
            prior = history[slot]
            if end not in exits:
                prior.append((gross, net))
            elif prior:
                control_gross, control_net = (sum(values) / len(prior) for values in zip(*prior))
                paired.append((gross, net, control_gross, control_net))
            else:
                unmatched += 1
    keys = ('signal_gross_bps', 'signal_net_bps', 'control_gross_bps', 'control_net_bps')
    means = {key: str(sum(values) / len(paired)) for key, values in zip(keys, zip(*paired))}
    return {'matched': len(paired), 'unmatched': unmatched, 'means': means}


def compare(inputs, year, quarter, *, matched=False):
    if quarter not in range(1, 5):
        raise ValueError('quarter must be 1 through 4')
    accepted = {symbol: {} for symbol in ARCHIVE_SHA256}
    excluded = {}
    reference_dates = set()
    for month in range(quarter * 3 - 2, quarter * 3 + 1):
        period = f'{year:04d}-{month:02d}'
        for symbol, days in accepted.items():
            report = evaluate(inputs / f'{symbol}.csv', inputs / f'{symbol}-{period}.json',
                              period, symbol, daily=True, include_intervals=matched)
            days.update(report['accepted_days'])
            for date, reason in report['rejected'].items():
                excluded.setdefault(date, {})[symbol] = reason
            reference_dates.update(report['accepted_days'])
            reference_dates.update(report['rejected'])
    common = sorted(set.intersection(*(set(days) for days in accepted.values())))
    stocks = {}
    for symbol, days in accepted.items():
        gross = entry = Decimal(0)
        net = dict.fromkeys(('0', '5', '10'), Decimal(0))
        trades = wins = pending = 0
        for date in common:
            session = days[date]
            pending += session['pending_next_bar']
            for trade in session['trades']:
                trades += 1
                entry += Decimal(str(trade['entry_price'])) * session['shares']
                gross += Decimal(trade['gross_twd'])
                base = Decimal(trade['net_twd'])
                net['0'] += base
                wins += int(base > 0)
                for bps, value in trade['net_twd_by_slippage_bps_per_side'].items():
                    net[bps] += Decimal(value)
        stocks[symbol] = dict(accepted_sessions=len(days), trades=trades, wins=wins,
                              pending=pending, entry_twd=str(entry), gross_twd=str(gross),
                              net_twd={k: str(v) for k, v in net.items()})
        if matched:
            stocks[symbol]['matched_baseline'] = matched_baseline(days, common)
    return dict(reference_sessions=len(reference_dates), common_dates=common,
                rejected=excluded, stocks=stocks)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('inputs', type=Path, help='SYMBOL.csv and SYMBOL-YYYY-MM.json files')
    parser.add_argument('year', type=int)
    parser.add_argument('quarter', type=int, choices=range(1, 5))
    parser.add_argument('--matched', action='store_true', help='compare with prior same-clock non-breakout bars')
    args = parser.parse_args()
    print(json.dumps(compare(args.inputs, args.year, args.quarter, matched=args.matched), indent=2))
