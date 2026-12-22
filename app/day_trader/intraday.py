"""Intraday (day-trade) research conditions from one session of 1-minute bars.

Bars come from Yuanta SPARK GetKLine (1-minute) via jobs.spark_intraday. Only
a compact summary of the session is stored; the score is rebuilt here when a
report is made, and only after the summary is checked against the official
daily close of the same session. Research only: never sizes or places trades.

Volume units from SPARK are not verified (shares or lots), so only relative
volume (the VWAP weighting) is used, never an absolute volume threshold.
"""
from datetime import datetime, time
from math import isclose, isfinite

SOURCE = 'yuanta_spark_1m'
VERSION = 2   # Older summaries fail complete() and are fetched again.
OPEN = time(9, 0)
CLOSE = time(13, 30)
MIDDAY = time(13, 0)
FIRST_BY = time(9, 1)          # First bar 09:00 (start-stamped) or 09:01 (end-stamped).
MIN_BARS = 240                 # 270 one-minute bars in a full session.
EPS = 1e-9                     # Float noise on prices of at most two decimals.
PRICE_TOLERANCE = 1e-6         # Float noise only: the close must equal the official close.

# Each condition: (metric, label, weight). All weights are equal on purpose.
CONDITIONS = (
    ('close_vwap', '收盤價不低於當日均價', 25),
    ('close_position', '收盤位於當日區間上段（≥60%）', 25),
    ('range_pct', '當日振幅至少2%', 25),
    ('late_strength', '收盤不低於13:00價格', 25),
)


def _finite(value):
    return type(value) in (int, float) and isfinite(value)


def summarize(bars, session_date):
    """Compact summary of one session, or None when the bars are incomplete.

    bars: SPARK rows {'time': ISO-8601 Taipei, 'open','high','low','close','volume_raw'}.
    """
    return summarize_why(bars, session_date)[0]


def summarize_why(bars, session_date):
    """(summary, '') or (None, fixed reason code) - the code says which check failed, so
    a symbol that never gets a summary can be fixed on evidence (no symbol or price in it)."""
    picked = []
    for bar in bars:
        try:
            at = datetime.fromisoformat(bar['time'])
            values = [float(bar[k]) for k in ('open', 'high', 'low', 'close')]
            volume = bar['volume_raw']
        except (KeyError, TypeError, ValueError):
            return None, 'bad_row'
        if at.date().isoformat() != session_date or not OPEN <= at.time() <= CLOSE:
            continue
        if not all(isfinite(v) and v > 0 for v in values) or type(volume) is not int or volume < 0:
            return None, 'bad_value'
        picked.append((at, values, volume))
    picked.sort(key=lambda item: item[0])
    # The last bar must be the 13:30 closing auction.
    if len(picked) < MIN_BARS:
        return None, 'few_bars'
    if picked[-1][0].time() != CLOSE:
        return None, 'no_close_bar'
    if len({item[0] for item in picked}) != len(picked):
        return None, 'duplicate_time'
    volume = sum(item[2] for item in picked)
    if volume <= 0:
        return None, 'no_volume'
    vwap = sum((v[1] + v[2] + v[3]) / 3 * vol for _, v, vol in picked) / volume
    if picked[0][0].time() > FIRST_BY:
        return None, 'late_first_bar'   # The opening minutes are missing.
    midday = [v[3] for at, v, _ in picked if at.time() == MIDDAY]
    if not midday:
        return None, 'no_1300_bar'   # No bar stamped exactly 13:00.
    return {'source': SOURCE, 'version': VERSION, 'date': session_date, 'bars': len(picked),
            'first': picked[0][0].isoformat(), 'last': picked[-1][0].isoformat(),
            'open': picked[0][1][0], 'high': max(v[1] for _, v, _ in picked),
            'low': min(v[2] for _, v, _ in picked), 'close': picked[-1][1][3],
            'vwap': vwap, 'close_1300': midday[-1], 'volume_raw': volume}, ''


def verified(summary, session_date, official_close):
    """True when the summary is for session_date and ends on the official close."""
    return complete(summary, session_date) and _finite(official_close) and isclose(
        summary['close'], official_close, abs_tol=PRICE_TOLERANCE)


def complete(summary, session_date):
    """Structural checks of a stored summary (everything but the official close)."""
    if not isinstance(summary, dict) or summary.get('source') != SOURCE or summary.get('version') != VERSION:
        return False
    if summary.get('date') != session_date or type(summary.get('bars')) is not int:
        return False
    if summary['bars'] < MIN_BARS:
        return False
    try:
        last = datetime.fromisoformat(summary['last'])
        first = datetime.fromisoformat(summary['first'])
    except (KeyError, TypeError, ValueError):
        return False
    if (last.date().isoformat() != session_date or last.time() != CLOSE
            or first.date() != last.date() or not OPEN <= first.time() <= FIRST_BY):
        return False
    if type(summary.get('volume_raw')) is not int or summary['volume_raw'] <= 0:
        return False
    keys = ('open', 'high', 'low', 'close', 'vwap', 'close_1300')
    if not all(_finite(summary.get(k)) and summary[k] > 0 for k in keys):
        return False
    if not summary['low'] <= min(summary['open'], summary['close']) <= max(summary['open'], summary['close']) <= summary['high']:
        return False
    if (not summary['low'] - EPS <= summary['vwap'] <= summary['high'] + EPS
            or not summary['low'] <= summary['close_1300'] <= summary['high']):
        return False
    return True


def score(summary):
    """Weighted pass rate (0-100) of CONDITIONS and the evaluated checks."""
    high, low, close = summary['high'], summary['low'], summary['close']
    span = high - low
    values = {
        'close_vwap': close - summary['vwap'],
        'close_position': (close - low) / span * 100 if span > 0 else 0.0,
        'range_pct': span / summary['open'] * 100,
        'late_strength': close - summary['close_1300'],
    }
    # Compare the raw differences with a float-noise tolerance (EPS), so an
    # exact threshold (10 -> 10.2 is 2%) passes and a real gap never does.
    passed = {
        'close_vwap': close - summary['vwap'] >= -EPS,
        'close_position': span > 0 and (close - low) - 0.6 * span >= -EPS,
        'range_pct': span - 0.02 * summary['open'] >= -EPS,
        'late_strength': close - summary['close_1300'] >= -EPS,
    }
    checks = [{'metric': m, 'label': label, 'weight': w, 'value': round(values[m], 4), 'passed': passed[m]}
              for m, label, w in CONDITIONS]
    total = sum(c['weight'] for c in checks)
    return round(100 * sum(c['weight'] for c in checks if c['passed']) / total, 2), checks


def summary_key(session_date, symbol):
    return f'intraday:minute:{session_date}:{symbol}'


THIN_KIND = 'thin_session'
THIN_AFTER = time(14, 30)   # Fetched this late, a short session is final (not a feed still filling).


def thin_key(session_date, symbol):
    """A session with fewer traded minutes than MIN_BARS: kept apart from summary_key on purpose,
    so complete()/verified() and the 當沖 ranking never see it (eligibility unchanged)."""
    return f'intraday:minute:thin:{session_date}:{symbol}'


def summarize_thin(bars, session_date):
    """Labelled record of a short session (few_bars), or None when rows are unusable.

    Same row checks as summarize_why; no 13:00/first-bar/close-bar requirements, because an
    illiquid stock may not trade in those minutes. Not a summary: no vwap-based scoring."""
    picked = []
    for bar in bars:
        try:
            at = datetime.fromisoformat(bar['time'])
            values = [float(bar[k]) for k in ('open', 'high', 'low', 'close')]
            volume = bar['volume_raw']
        except (KeyError, TypeError, ValueError):
            return None
        if at.date().isoformat() != session_date or not OPEN <= at.time() <= CLOSE:
            continue
        if not all(isfinite(v) and v > 0 for v in values) or type(volume) is not int or volume < 0:
            return None
        picked.append((at, values, volume))
    if not picked or len(picked) >= MIN_BARS or len({item[0] for item in picked}) != len(picked):
        return None
    picked.sort(key=lambda item: item[0])
    return {'source': SOURCE, 'version': VERSION, 'kind': THIN_KIND, 'reason': 'few_bars', 'date': session_date,
            'bars': len(picked), 'min_bars': MIN_BARS, 'first': picked[0][0].isoformat(),
            'last': picked[-1][0].isoformat(), 'open': picked[0][1][0], 'high': max(v[1] for _, v, _ in picked),
            'low': min(v[2] for _, v, _ in picked), 'close': picked[-1][1][3],
            'volume_raw': sum(item[2] for item in picked)}


def is_thin(record, session_date):
    return (isinstance(record, dict) and record.get('kind') == THIN_KIND and record.get('source') == SOURCE
            and record.get('version') == VERSION and record.get('date') == session_date
            and type(record.get('bars')) is int and 0 < record['bars'] < MIN_BARS)
