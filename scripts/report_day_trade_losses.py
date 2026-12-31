"""Why does the 5-minute breakout lose? Exploration of past data only; never evidence of an edge.

  python -m scripts.report_day_trade_losses ARCHIVE_DIR LAST_DAY

Splits the replayed trades (same signals, same fixed exits, one more exit at 13:25) into gross
return, slippage with tick rounding, commission and tax, all in bps of the entry value. The market
column is the mean return of every stock of the sample over the same minutes: what holding anything
at that time earned, not a portfolio. The replay drops signals whose next hour has a bar without
trades, which is known only later; exits_all_signals keeps them, sold at the last traded price. Groups use only what was known at the signal, but their edges are sample
quantiles, so a good group found here is a guess to be registered and tested on other data.
Standard errors are clustered by day, because signals of one day move together.
"""
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from functools import partial
from pathlib import Path

import numpy as np
import pandas as pd

from app.day_trader.holding_periods import SHARES, _breakout_windows
from app.day_trader.tick_costs import round_trip_tick_costs
from scripts.report_limit_stress import FORWARD_START, load

EXITS = {'5m': 1, '15m': 3, '30m': 6, '60m': 12}
SLIPPAGE = '5'


def one(path, last_day):
    """(one row per signal, the stock's own returns per entry bar)."""
    symbol = path.stem + '.TW'
    sessions, _, references, _ = load(path, last_day)
    days = sorted(sessions)
    turnover = pd.Series({day: sum(b.close * b.volume for b in sessions[day]) for day in days}, dtype=float)
    known = turnover.shift(1).rolling(20, min_periods=10).median()
    trades, market = [], []
    for day in days:
        bars = sessions[day]
        opens, closes = np.array([b.open for b in bars]), np.array([b.close for b in bars])
        # Return of simply holding over the same minutes, per entry bar.
        held = {name: np.append(closes[n - 1:] / opens[:len(opens) - n + 1] - 1, [np.nan] * (n - 1))
                for name, n in EXITS.items()} | {'close': closes[-1] / opens - 1}
        market.append(pd.DataFrame({
            'day': day, 'bar': range(len(bars)), 'since_open': closes / opens[0] - 1,
            'daily': closes[-1] / references[day] - 1 if day in references else np.nan, **held}))
        if day not in references:
            continue
        for i, window, reason in _breakout_windows(symbol, bars):
            if reason == 'incomplete' or window[0].volume <= 0:
                continue
            entry = window[0].open
            before = bars[i - 20:i + 1]
            row = {'symbol': path.stem, 'day': day, 'bar': i + 1, 'traded': reason is None,
                   'price': bars[i].close, 'turnover': known[day],
                   'range': np.mean([b.high / b.low - 1 for b in before]),
                   'volume_ratio': before[-1].volume / np.mean([b.volume for b in before[:-1]]),
                   'day_gain': before[-1].close / references[day] - 1}
            for name, n in {**EXITS, 'close': len(bars) - i - 1}.items():
                last = bars[i + n]
                costs = round_trip_tick_costs(symbol, last.timestamp, entry, last.close, SHARES)[SLIPPAGE]
                bps = 10000 / (entry * SHARES)
                gross = (last.close - entry) * SHARES
                row |= {(name, 'gross'): gross * bps,
                        (name, 'slippage'): (float(costs['gross_twd']) - gross) * bps,
                        (name, 'commission'): -float(costs['commission_twd']) * bps,
                        (name, 'tax'): -float(costs['sell_tax_twd']) * bps,
                        (name, 'net'): float(costs['net_twd']) * bps}
            trades.append(row)
    return trades, pd.concat(market) if market else None


def clustered(values, days):
    """(mean, standard error clustered by day)."""
    values = pd.Series(np.asarray(values, dtype=float))
    residual = (values - values.mean()).groupby(np.asarray(days)).sum()
    return values.mean(), float(np.sqrt((residual ** 2).sum()) / len(values))


def _summary(frame, name):
    mean, error = clustered(frame[name, 'gross'], frame['day'])
    excess, excess_error = clustered(frame[name, 'gross'] - frame[name, 'market'], frame['day'])
    return {'trades': len(frame), 'days': int(frame['day'].nunique()),
            **{part: round(float(frame[name, part].mean()), 2)
               for part in ('gross', 'slippage', 'commission', 'tax', 'net', 'market')},
            'gross_se': round(error, 2), 'excess': round(excess, 2), 'excess_se': round(excess_error, 2),
            'gross_median': round(float(frame[name, 'gross'].median()), 2),
            'gross_win_rate': round(float((frame[name, 'gross'] > 0).mean()), 4),
            'net_win_rate': round(float((frame[name, 'net'] > 0).mean()), 4)}


def report(directory, last_day):
    if last_day >= FORWARD_START:
        raise ValueError('the registered forward cohort is evaluated once, by its own script')
    with ProcessPoolExecutor() as pool:
        parts = list(pool.map(partial(one, last_day=last_day), sorted(Path(directory).glob('*.csv'))))
    frame = pd.DataFrame([row for trades, _ in parts for row in trades])
    market = pd.concat([part for _, part in parts if part is not None]).groupby(['day', 'bar']).mean()
    keys = pd.MultiIndex.from_frame(frame[['day', 'bar']])
    for name in (*EXITS, 'close'):
        frame[name, 'market'] = market[name].reindex(keys).values * 10000
    # The market up to the signal bar, which closes just before the entry bar opens.
    frame['market_day'] = market['since_open'].reindex(
        pd.MultiIndex.from_arrays([frame['day'], frame['bar'] - 1])).values
    trend = market['daily'].groupby('day').first().shift(1).rolling(20).sum()
    frame['market_20d'] = trend.reindex(frame['day']).values
    everything, frame = frame, frame[frame['traded']].reset_index(drop=True)
    groups = {
        'time': pd.cut(frame['bar'], [0, 30, 36, 60], labels=['to 11:35', '11:40 to 12:05', 'from 12:10']),
        'year': pd.Series([day.year for day in frame['day']]).astype(str),
        'market_day': np.where(frame['market_day'] > 0, 'up since open', 'down since open'),
        'market_20d': np.where(frame['market_20d'].isna(), 'unknown',
                               np.where(frame['market_20d'] > 0, 'rising', 'falling')),
        **{key: pd.qcut(frame[key].rank(method='first'), 4, labels=['Q1 low', 'Q2', 'Q3', 'Q4 high'])
           for key in ('range', 'turnover', 'volume_ratio', 'price', 'day_gain')}}
    out = {'tradable': False, 'exploratory': True, 'stocks': int(frame['symbol'].nunique()),
           'first_day': str(frame['day'].min()), 'last_day': str(frame['day'].max()), 'signals': len(frame),
           'exits_all_signals': {name: _summary(everything, name) for name in (*EXITS, 'close')},
           'exits': {name: _summary(frame, name) for name in (*EXITS, 'close')}, 'groups': {}}
    for key, labels in groups.items():
        labels = pd.Series(np.asarray(labels, dtype=object), index=frame.index)
        out['groups'][key] = {str(label): {name: _summary(part, name) for name in ('60m', 'close')}
                              for label, part in frame.groupby(labels)}
    return out


if __name__ == '__main__':
    print(json.dumps(report(sys.argv[1], date.fromisoformat(sys.argv[2])), indent=1))
