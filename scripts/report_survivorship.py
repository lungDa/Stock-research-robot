"""How much do results change once delisted stocks are included? Offline, research only.

  python -m scripts.report_survivorship DAILY_DIR DELISTED.json

DAILY_DIR holds <code>.json = [[date, open, close], ...] with raw prices; DELISTED.json is
{code: first date without trading}, from the exchanges' delisting lists, without transfers to the
other exchange. The entry rule is the swing trend rule alone (no archived risk level existed), and
prices are not adjusted for corporate actions, so only the gap between the groups is meaningful.
"""
import json
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, time
from functools import partial
from pathlib import Path

import pandas as pd

from app.services.defensive_model import HOLDING_SESSIONS, backtest
from app.services.defensive_swing import swing_action
from app.services.freshness import TAIPEI
from app.services.limit_fills import opening_states
from app.trading.performance_stats import summarize_returns

ALMOST_NOTHING = 1e-4   # Worst case: 0.01% of the last traded price.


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


def report(directory, delisted):
    stocks = {}
    for path in sorted(Path(directory).glob('*.json')):
        # The code may trade again after a delisting, under another company: not this stock.
        rows = [row for row in json.loads(path.read_text()) if row[0] < delisted.get(path.stem, '9999')]
        if rows:
            stocks[path.stem] = rows
    days = sorted({row[0] for rows in stocks.values() for row in rows})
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
    print(json.dumps(report(sys.argv[1], json.loads(Path(sys.argv[2]).read_text())), indent=1))
