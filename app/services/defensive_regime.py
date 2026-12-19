"""Electronics-sector trend label (bull / bear / sideways) at a signal time.

Rule: close above its 60-session average with that average higher than 20
sessions earlier = bull; below and falling = bear; otherwise sideways. Needs 80
consecutive exchange sessions with a verified TWSE electronics index close; a
gap gives 'unknown' (no forward fill). It labels trades for grouping only and
never changes an entry or exit. This is a sector trend, not the whole market.

Modes:
- strict: every close used must have been observed (observed_at) no later than
  the signal. Closes backfilled later are not used, so early history is mostly
  'unknown' until the archive has grown day by day.
- descriptive: uses the archive as it is now; labelled separately.
"""
from bisect import bisect_right
from datetime import datetime
from math import isfinite

from app.services.freshness import TAIPEI

MA_WINDOW = 60
SLOPE_SESSIONS = 20
NEEDED = MA_WINDOW + SLOPE_SESSIONS
REGIMES = ("bull", "bear", "sideways", "unknown")
INDEX_KEY = "tw_electronics"


def classify(closes):
    """Label from the last NEEDED closes (oldest first)."""
    if len(closes) < NEEDED or any(type(v) not in (int, float) or not isfinite(v) or v <= 0 for v in closes):
        return "unknown"
    closes = closes[-NEEDED:]
    ma_now = sum(closes[-MA_WINDOW:]) / MA_WINDOW
    ma_before = sum(closes[:MA_WINDOW]) / MA_WINDOW
    close, slope = closes[-1], ma_now / ma_before - 1
    if close > ma_now and slope > 0:
        return "bull"
    if close < ma_now and slope < 0:
        return "bear"
    return "sideways"


def _closes(row):
    closes = row.get("closes")
    return closes if isinstance(closes, dict) else {}


def _observed(row):
    try:
        stamp = datetime.fromisoformat(row["observed_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return stamp if stamp.utcoffset() is not None else None


def regime_at(index_rows, sessions, signal_at, *, strict=True, key=INDEX_KEY):
    """index_rows: {date: {'closes': {key: value}, 'observed_at': iso}}; sessions: every
    exchange session date (ISO strings, ascending), including days with no row."""
    if signal_at.utcoffset() is None:
        raise ValueError("signal_at must be timezone-aware")
    day = signal_at.astimezone(TAIPEI).date().isoformat()

    def close(date):
        row = index_rows.get(date)
        if not isinstance(row, dict):
            return None
        value = _closes(row).get(key)
        if type(value) not in (int, float) or not isfinite(value) or value <= 0:
            return None
        if strict:
            observed = _observed(row)
            if observed is None or observed > signal_at:
                return None
        return float(value)

    def not_yet_published(date):
        # A valid close that was only observed after the signal (strict mode). Missing or
        # damaged rows are not this case: they give 'unknown'.
        row = index_rows.get(date)
        if not strict or not isinstance(row, dict):
            return False
        value = _closes(row).get(key)
        observed = _observed(row)
        return (type(value) in (int, float) and isfinite(value) and value > 0
                and observed is not None and observed > signal_at)

    last = bisect_right(sessions, day) - 1
    end = last
    if 0 <= last and sessions[last] == day and not_yet_published(day):
        end = last - 1  # The signal day's close came out after the signal: end one session earlier.
    if end < NEEDED - 1:
        return "unknown"
    values = [close(date) for date in sessions[end - NEEDED + 1:end + 1]]
    if any(value is None for value in values):
        return "unknown"
    return classify(values)
