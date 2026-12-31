"""How much do results change once delisted stocks are included? Offline, research only.

  python -m scripts.report_survivorship MARKET_HISTORY_DIR
  python -m scripts.report_survivorship DAILY_DIR DELISTED.json

MARKET_HISTORY_DIR comes from scripts/collect_market_history.py: both exchanges, everything that
traded on each day, and the official delisting lists. The report then also counts how many delisted
stocks are covered (enough unbroken trading for the entry rule) and lists the others.

DAILY_DIR holds <code>.json = [[date, open, close], ...] with raw prices; DELISTED.json is
{code: first date without trading}, from the exchanges' delisting lists, without transfers to the
other exchange. The entry rule is the swing trend rule alone (no archived risk level existed), and
prices are not adjusted for corporate actions, so only the gap between the groups is meaningful.
"""
import csv
import gzip
import json
import sys
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, time, timedelta
from functools import partial
from pathlib import Path

import pandas as pd

from app.services.defensive_model import HOLDING_SESSIONS, backtest
from app.services.defensive_swing import swing_action
from app.services.freshness import TAIPEI
from app.services.limit_fills import opening_states
from app.trading.performance_stats import summarize_returns

ALMOST_NOTHING = 1e-4   # Worst case: 0.01% of the last traded price.
MIN_SESSIONS = 61       # The entry rule needs a 60-day average and a session to buy on.


def study(rows, days, delisted=None):
    """{(case, holding): (net returns, fill counts)}. Survivors have one case."""
    bars = {row[0]: row for row in rows}
    raw = [{'date': day, 'open': o, 'close': c} for day, o, c in rows]
    opens = pd.DatetimeIndex([datetime.combine(date.fromisoformat(day), time(9), TAIPEI) for day in days])
    # Every market session stays in the index: a halted day is a gap, not a skipped day.
    prices = pd.Series([bars[day][1] if day in bars else None for day in days], index=opens, dtype=float)
    closes = pd.Series([bars[day][2] if day in bars else None for day in days], index=opens, dtype=float)
    ma20, ma60 = closes.rolling(20).mean(), closes.rolling(60).mean()
    signals = {stamp.replace(hour=18): {'action': 'buy', 'level': 3, 'benchmark': 'combined'}
               for stamp, c, a, b in zip(opens, closes, ma20, ma60) if swing_action(c, a, b, 3, False) == 'buy'}
    ends = [('listed', {})]
    if delisted is not None:
        at = datetime.combine(date.fromisoformat(delisted), time(0), TAIPEI)
        last = closes.dropna().iloc[-1]
        ends = [('last_price', {'delisted_at': at, 'final_price': float(last)}),
                ('worthless', {'delisted_at': at, 'final_price': float(last) * ALMOST_NOTHING})]
    out = {}
    for holding in HOLDING_SESSIONS:
        for name, extra in ends:
            trial = backtest(prices, signals, opens[-1], 5, holding, allow_missing_opens=True, asset_type='STOCK',
                             limit_states=opening_states(days, raw, [], 'STOCK'), **extra)
            out[name, holding] = ([t['net_return_by_slippage_bps']['5'] for t in trial['trades']],
                                  trial['limit_fills'])
    return out


def _one(days, item):
    rows, delisted = item
    return delisted is not None, study(rows, days, delisted)


def _longest_run(days, traded):
    """Most sessions in a row with a trade: the averages of the entry rule accept no gap."""
    best = run = 0
    for day in days:
        run = run + 1 if day in traded else 0
        best = max(best, run)
    return best


def load_history(root):
    """({code: rows}, {code: delisting day}, sessions, coverage) from a market history directory.

    An OTC company that goes on under the same code and quoted name on the TWSE within days only
    moved: its history continues. Any other later use of a delisted code is another company, and
    its rows are left out."""
    root = Path(root)
    rows, names, days = defaultdict(lambda: defaultdict(dict)), {}, {'sii': set(), 'otc': set()}
    for path in sorted(root.glob('*/*/*.csv.gz')):
        market, day = path.parts[-3], path.name[:10]
        days[market].add(day)
        with gzip.open(path, 'rt', encoding='utf-8', newline='') as stream:
            for row in csv.DictReader(stream):
                names[market, row['code'], day] = row['name']
                try:
                    traded = [day, float(row['open']), float(row['close'])]
                except ValueError:   # '--': listed, but no trade that day.
                    traded = None
                rows[row['code']][market][day] = traded if traded and float(row['shares'] or 0) > 0 else None
    if not days['sii'] | days['otc']:
        raise SystemExit('no session collected yet')
    first, last = min(days['sii'] | days['otc']), max(days['sii'] | days['otc'])
    # A weekday neither saved nor known to be closed was not collected: a break, not a holiday.
    closed = {path.name[:10] for path in root.glob('*/*/*.closed')}
    span = (date.fromisoformat(last) - date.fromisoformat(first)).days
    weekdays = {str(day) for day in (date.fromisoformat(first) + timedelta(i) for i in range(span + 1))
                if day.weekday() < 5}
    uncollected = weekdays - days['sii'] - days['otc'] - closed
    sessions = sorted(days['sii'] | days['otc'] | uncollected)
    listed = {'sii': {}, 'otc': {}}
    lists = sorted((root / 'delisted').glob('*.json'))
    if not (any(path.stem[-4:] <= first[:4] for path in lists) and lists[-1].name[:10] >= last):
        raise SystemExit('no delisting list covering the first and the last session')
    for path in lists:
        for market, codes in json.loads(path.read_text(encoding='utf-8')).items():
            for code, entry in codes.items():   # A code listed twice was two companies: the first counts.
                listed[market][code] = min(listed[market].get(code, entry), entry)
    if not all(listed.values()):   # Without it, delisted stocks would pass for survivors.
        raise SystemExit('a delisting list is empty')

    def moved_to_twse(code, day):
        old = [d for d in rows[code]['otc'] if d < day]
        new = [d for d in rows[code]['sii'] if d >= day]
        return (bool(old and new) and names['otc', code, max(old)] == names['sii', code, min(new)]
                and (date.fromisoformat(min(new)) - date.fromisoformat(day)).days <= 10)

    gone, moved, reused, missing, outside = {}, [], [], {}, []
    for market, codes in listed.items():
        for code, (day, name, reason) in codes.items():
            if not first < day <= last:
                outside.append(code)
            elif market == 'otc' and moved_to_twse(code, day):
                moved.append(code)
            else:
                gone[code] = min(day, gone.get(code, day))
    for code, day in gone.items():
        for by_day in rows[code].values():
            if any(d >= day for d in by_day):
                reused.append(code)
            for d in [d for d in by_day if d >= day]:
                del by_day[d]
        run = _longest_run(sessions, {d for by_day in rows[code].values() for d, bars in by_day.items() if bars})
        if run < MIN_SESSIONS:
            market = next(m for m in listed if code in listed[m])
            missing[code] = {'market': market, 'name': listed[market][code][1], 'delisted': day,
                             'list_reason': listed[market][code][2], 'longest_run_of_traded_sessions': run}
    stocks = {}
    for code, markets in rows.items():
        merged = {**markets['otc'], **{d: bars for d, bars in markets['sii'].items() if bars or d not in markets['otc']}}
        bars = [merged[d] for d in sorted(merged) if merged[d]]
        if bars:
            stocks[code] = bars
    if not stocks:
        raise SystemExit('no traded prices collected yet')
    coverage = {'first_day': first, 'last_day': last, 'sessions': {m: len(d) for m, d in days.items()},
                # Both exchanges share one calendar: a day of only one market is still to be collected.
                'uncollected_weekdays': len(uncollected),
                'days_of_one_market_only': len(days['sii'] ^ days['otc']),
                'delisted': len(gone), 'covered': len(gone) - len(missing), 'missing': missing,
                'moved_to_twse': sorted(moved), 'code_used_again_later': sorted(set(reused)),
                'outside_the_dates': sorted(outside)}
    return stocks, gone, sessions, coverage


def report(directory, delisted):
    if not delisted:
        raise ValueError('without a delisting list every stock would pass for a survivor')
    stocks = {}
    for path in sorted(Path(directory).glob('*.json')):
        # The code may trade again after a delisting, under another company: not this stock.
        rows = [row for row in json.loads(path.read_text()) if row[0] < delisted.get(path.stem, '9999')]
        if rows:
            stocks[path.stem] = rows
    return compare(stocks, delisted)


def compare(stocks, delisted, sessions=None):
    days = sessions or sorted({row[0] for rows in stocks.values() for row in rows})
    # A stock delisted after the data ends still traded throughout: it counts as listed here.
    gone = {code: day for code, day in delisted.items() if day <= days[-1]}
    with ProcessPoolExecutor() as pool:
        results = list(pool.map(partial(_one, days), [(rows, gone.get(code)) for code, rows in stocks.items()], chunksize=8))
    out = {'sessions': [days[0], days[-1], len(days)], 'listed': sum(not was for was, _ in results),
           'delisted': sum(was for was, _ in results), 'holding': {}}
    for holding in HOLDING_SESSIONS:
        def pool_of(case):
            return [value for was, result in results if was == (case != 'listed')
                    for value in result[case, holding][0]]
        listed = pool_of('listed')
        row = {'survivors_only': _summary(listed)}
        for case in ('last_price', 'worthless'):
            row['with_delisted_' + case] = _summary(listed + pool_of(case))
            row['delisted_only_' + case] = _summary(pool_of(case))
        fills = Counter()
        for was, result in results:
            if was:
                fills.update(result['last_price', holding][1])
        row['delisted_fills'] = {key: int(value) for key, value in fills.items()}
        out['holding'][holding] = row
    return out


def _summary(values):
    """Independent trades of many stocks overlap: averages only, never compounded."""
    stats = summarize_returns(values)
    return {'trades': stats['trades'], 'win_rate': stats['win_rate'], 'mean_net_return': stats['expectancy']}


if __name__ == '__main__':
    if len(sys.argv) > 2:
        result = report(sys.argv[1], json.loads(Path(sys.argv[2]).read_text()))
    else:
        *history, coverage = load_history(sys.argv[1])
        result = {'coverage': coverage, **compare(*history)}
    print(json.dumps(result, indent=1, ensure_ascii=False))
