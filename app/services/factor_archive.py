"""What the rankings knew each evening, kept for later out-of-sample tests.

The live reports overwrite themselves and annual data is corrected in place, so a day that is not
kept can never be rebuilt as it was seen. One document per market day, first write wins, never
updated. Scores use the default rules and official data only: no personal settings or imports.
"""
import os

from app.db import claim, get
from app.services.market_coverage import registry
from app.services.multifactor import ANNUAL, DEFAULT, config_hash, evaluate

SCHEMA = 1
FACTORS = f'research:factors:v{SCHEMA}:'
FOUR = f'research:four_rankings:v{SCHEMA}:'
DEFENSIVE = f'research:defensive:v{SCHEMA}:'
METRICS = [rule['metric'] for rule in DEFAULT['stock_rules'] if rule['enabled']]
MIN_COVERAGE = .95     # Share of the official registry that was priced; a thinner day is not kept.
WRITE_SECONDS = 20


def snapshot(items, coverage, *, target, now, scored_at, public_rows=None, missing_prices=(), partial=False):
    """One row per stock: [close, fundamental, technical, [metric values]]; None = not known then."""
    from app.day_trader.reporting import _component
    stocks, today = {}, now.date()
    for data, rows in items:
        symbol = data['symbol']
        checks = evaluate(data, DEFAULT, (public_rows or {}).get(symbol, rows), today)['checks']
        values = {check['metric']: check['value'] for check in checks}
        stocks[symbol] = [
            data.get('price'),
            _component([check for check in checks if check['metric'] in ANNUAL]),
            _component([check for check in checks if check['metric'] not in ANNUAL]),
            [None if values.get(metric) is None else round(values[metric], 4) for metric in METRICS]]
    return {'schema': SCHEMA, 'as_of': str(target), 'scored_at': scored_at,
            'commit': os.getenv('GITHUB_SHA', '')[:12], 'config_hash': config_hash(DEFAULT),
            'metrics': METRICS, 'columns': ['close', 'fundamental', 'technical', 'values'],
            'universe_partial': bool(partial), 'coverage': dict(coverage),
            'missing_prices': sorted(missing_prices), 'stocks': stocks}


def keep_factors(items, coverage, **details):
    """Archive the evening's market. Returns a fixed state code; never raises (reports come first)."""
    try:
        # Per market against the official company list, not the run's own universe: a run that
        # lost part of its universe must not take the day's only slot.
        priced = {data['symbol'] for data, _ in items}
        for market in ('TW', 'TWO'):
            listed = registry(get('official:catalog:' + market, {}), market)
            if not listed or sum(f'{code}.{market}' in priced for code in listed) < MIN_COVERAGE * len(listed):
                return 'incomplete'
        document = snapshot(items, coverage, **details)
        return 'kept' if claim(FACTORS + document['as_of'], document, WRITE_SECONDS) else 'already_kept'
    except Exception as exc:
        return 'failed_' + type(exc).__name__


def keep(prefix, day, document):
    """First write wins for a finished ranking document; same contract as keep_factors."""
    try:
        return 'kept' if claim(f'{prefix}{day}', {'schema': SCHEMA, **document}, WRITE_SECONDS) else 'already_kept'
    except Exception as exc:
        return 'failed_' + type(exc).__name__
