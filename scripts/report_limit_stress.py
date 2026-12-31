"""Before/after daily price limits for the day-trade replay on past 5-minute archives. Offline.

  python -m scripts.report_limit_stress ARCHIVE_DIR LAST_DAY [MARGIN]

ARCHIVE_DIR holds <code>.csv in the yfinance layout (TWSE stocks). LAST_DAY keeps the registered
forward cohort out: any day from 2027-01-01 on is refused. The reference is the archive's last
price of the previous session. The archive lacks the 13:30 closing auction, so it can differ from
the official close: run once with MARGIN 0 and once with 0.01 for a range. Real prices cannot leave
the band, so a day more than 1% outside it has a wrong reference (ex-dates, wrong data): unknown.
"""
import json
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path

import pandas as pd

from app.day_trader.atr_exits import compare_atr_exit_modes
from app.day_trader.holding_periods import compare_holding_periods
from app.day_trader.limit_stress import limit_stress
from app.day_trader.performance import matched_exit_rows
from app.day_trader.replay import breakout_outcomes
from app.day_trader.signals import Bar
from app.services.freshness import TAIPEI
from app.services.limit_fills import limit_prices

BAND_TOLERANCE = Decimal('0.01')
FORWARD_START = date(2027, 1, 1)
STARTS = [(datetime(2000, 1, 1, 9, 5) + timedelta(minutes=5 * i)).time() for i in range(52)]


def load(path, last_day):
    """(replay sessions, traded bars, references, unjudged days). The replay needs every bar, so
    a five-minute gap (no trade) becomes a flat bar without volume, which it refuses to trade
    through. As in the evidence reports it starts at 09:05: the archive omits the first volume."""
    frame = pd.read_csv(path)
    frame['at'] = pd.to_datetime(frame['Datetime'], utc=True).dt.tz_convert(TAIPEI)
    frame = frame.sort_values('at').drop_duplicates('at')
    frame = frame.dropna(subset=['Open', 'High', 'Low', 'Close', 'Volume'])   # No trade in that bar.
    sessions, traded, references, previous, unjudged = {}, {}, {}, None, 0
    for day, rows in frame.groupby(frame['at'].dt.date):
        if day > last_day:
            break
        prices = {at.time(): tuple(round(float(v), 2) for v in values[:4]) + (float(values[4]),)
                  for at, values in zip(rows['at'], rows[['Open', 'High', 'Low', 'Close', 'Volume']].values)}
        reference, previous = previous, round(float(rows['Close'].iloc[-1]), 2)
        if reference is None:
            continue
        low, high = limit_prices(reference, 'STOCK', day)
        if (Decimal(str(min(v[2] for v in prices.values()))) < low * (1 - BAND_TOLERANCE)
                or Decimal(str(max(v[1] for v in prices.values()))) > high * (1 + BAND_TOLERANCE)):
            unjudged += 1
        else:
            references[day] = reference
        traded[day] = [_bar(day, start, prices[start]) for start in (time(9), *STARTS)
                       if start in prices and (prices[start][4] > 0 or start == time(9))]
        if time(9) not in prices:
            continue
        close, bars = prices[time(9)][3], []
        for start in STARTS:
            values = prices.get(start) or (close, close, close, close, 0.)
            close = values[3]
            bars.append(_bar(day, start, values))
        sessions[day] = bars
    return sessions, traded, references, unjudged


def _bar(day, start, values):
    return Bar(datetime.combine(day, start, TAIPEI) + timedelta(minutes=5), *values)


def one(path, last_day, margin):
    symbol = path.stem + '.TW'
    sessions, traded, references, unjudged = load(path, last_day)
    rows, illiquid = {}, 0
    for bars in sessions.values():
        holding = compare_holding_periods(symbol, bars)
        illiquid += holding['illiquid']
        for name, trades in matched_exit_rows(breakout_outcomes(symbol, bars), holding,
                                              *compare_atr_exit_modes(symbol, bars))[1].items():
            rows.setdefault(name, []).extend(trades)
    return limit_stress(symbol, traded, references, rows, margin), len(sessions), unjudged, illiquid


def report(directory, last_day, margin=Decimal(0)):
    if last_day >= FORWARD_START:
        raise ValueError('the registered forward cohort is evaluated once, by its own script')
    counts, totals = Counter(), {}
    paths = sorted(Path(directory).glob('*.csv'))
    with ProcessPoolExecutor() as pool:
        for result, sessions, unjudged, illiquid in pool.map(partial(one, last_day=last_day, margin=margin), paths):
            counts.update({k: v for k, v in result.items() if type(v) is int})
            counts.update(sessions=sessions, days_outside_band=unjudged, illiquid_signals_excluded=illiquid)
            for bps, strategies in result['by_slippage_bps_per_side'].items():
                for name, sides in strategies.items():
                    for side, stats in sides.items():
                        total = totals.setdefault(bps, {}).setdefault(name, {}).setdefault(
                            side, {'trades': 0, 'wins': 0, 'net_twd': Decimal(0)})
                        for key in total:
                            total[key] += type(total[key])(stats[key])
    for strategies in totals.values():
        for sides in strategies.values():
            for total in sides.values():
                n = total['trades']
                total['mean_net_twd'] = round(float(total['net_twd'] / n), 2) if n else None
                total['net_twd'] = float(total['net_twd'])
    return {'tradable': False, 'stocks': len(paths), 'last_day': last_day.isoformat(), 'margin': str(margin), **counts,
            'by_slippage_bps_per_side': totals}


if __name__ == '__main__':
    print(json.dumps(report(sys.argv[1], date.fromisoformat(sys.argv[2]),
                            Decimal(sys.argv[3] if len(sys.argv) > 3 else 0)), indent=1))
