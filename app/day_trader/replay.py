"""Replay completed five-minute Taiwan bars from a caller-supplied historical snapshot."""
from datetime import datetime, time, timedelta
from math import isfinite

from app.agents.audit_policy import origin
from app.day_trader.signals import Bar, analyze
from app.services.freshness import TAIPEI
from app.services.trading_calendar import session


def replay(symbol, snapshot, now, read):
    missing = {'scope': 'historical_5m_replay', 'signal': 'INSUFFICIENT_DATA', 'tradable': False}
    if not isinstance(snapshot, dict) or snapshot.get('symbol') != symbol:
        return missing
    if origin(snapshot.get('source_url')) not in {'twse.com.tw', 'tpex.org.tw', 'finmindtrade.com'}:
        return missing
    rows = snapshot.get('bars')
    if not isinstance(rows, list) or not 21 <= len(rows) <= 54:
        return missing
    bars = []
    try:
        for row in rows:
            if row['completed'] is not True or row['symbol'] != symbol:
                return missing
            end = datetime.fromisoformat(row['end'])
            if end.utcoffset() is None:
                return missing
            end = end.astimezone(TAIPEI)
            if (end > now or not time(9, 5) <= end.time() <= time(13, 30)
                    or end.minute % 5 or end.second or end.microsecond):
                return missing
            if bars and end - bars[-1].timestamp != timedelta(minutes=5):
                return missing
            values = [row[key] for key in ('open', 'high', 'low', 'close', 'volume')]
            if any(type(v) not in (float, int) or not isfinite(v) for v in values):
                return missing
            bars.append(Bar(end, *values))
        if session(end.date(), read) is not True:
            return missing
        signal = analyze(symbol, bars)
    except (ValueError, TypeError, KeyError, OverflowError):
        return missing
    return {**signal, 'scope': 'historical_5m_replay', 'as_of': end.isoformat(),
            'source_url': snapshot['source_url'], 'samples': len(bars)}
