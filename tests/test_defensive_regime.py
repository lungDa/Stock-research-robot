from datetime import datetime, timedelta

import pandas as pd
import pytest

from app.services.defensive_regime import NEEDED, classify, regime_at
from app.services.freshness import TAIPEI


def archive(values, observed_lag_hours=5):
    days = pd.bdate_range(end='2026-12-01', periods=len(values)).strftime('%Y-%m-%d').tolist()
    rows = {day: {'closes': {'tw_electronics': value},
                  'observed_at': (datetime.fromisoformat(day + 'T13:30:00+08:00')
                                  + timedelta(hours=observed_lag_hours)).isoformat()}
            for day, value in zip(days, values)}
    return days, rows


def at(day, hour=19):
    return datetime.fromisoformat(f'{day}T{hour:02d}:00:00+08:00')


def test_classify_rules():
    assert classify([float(v) for v in range(1, NEEDED + 1)]) == 'bull'
    assert classify([float(v) for v in range(NEEDED, 0, -1)]) == 'bear'
    assert classify([100.] * NEEDED) == 'sideways'
    assert classify([100.] * (NEEDED - 1)) == 'unknown'
    # Rising average but close dips below it: conflicting signs are sideways.
    assert classify([float(v) for v in range(1, NEEDED)] + [1.]) == 'sideways'


def test_exactly_enough_sessions_and_gaps():
    days, rows = archive([float(v) for v in range(1, NEEDED + 1)])
    assert regime_at(rows, days, at(days[-1])) == 'bull'
    assert regime_at(rows, days, at(days[-2])) == 'unknown'  # 79 sessions
    rows.pop(days[40])
    assert regime_at(rows, days, at(days[-1])) == 'unknown'


def test_strict_mode_ignores_closes_observed_after_the_signal():
    days, rows = archive([float(v) for v in range(1, NEEDED + 2)])
    # The signal day's close is not seen until later: fall back one session.
    rows[days[-1]]['observed_at'] = at(days[-1], 23).isoformat()
    assert regime_at(rows, days, at(days[-1], 19)) == 'bull'
    # A backfilled close in the middle of the window makes the strict label unknown.
    rows[days[30]]['observed_at'] = '2026-12-20T10:00:00+08:00'
    assert regime_at(rows, days, at(days[-1], 19)) == 'unknown'
    assert regime_at(rows, days, at(days[-1], 19), strict=False) == 'bull'


def test_later_prices_do_not_change_an_earlier_label():
    values = [float(v) for v in range(1, NEEDED + 1)] + [1.] * 30
    days, rows = archive(values)
    signal = at(days[NEEDED - 1])
    assert regime_at(rows, days, signal) == 'bull'
    for day in days[NEEDED:]:
        rows[day]['closes']['tw_electronics'] = 99999.
    assert regime_at(rows, days, signal) == 'bull'


def test_requires_aware_signal_time():
    days, rows = archive([1.] * NEEDED)
    with pytest.raises(ValueError):
        regime_at(rows, days, datetime(2026, 12, 1, 19))


def test_damaged_closes_structure_is_unknown():
    days, rows = archive([float(v) for v in range(1, NEEDED + 1)])
    rows[days[-1]]['closes'] = ['bad']
    assert regime_at(rows, days, at(days[-1])) == 'unknown'
    rows[days[-1]]['closes'] = 'bad'
    assert regime_at(rows, days, at(days[-1]), strict=False) == 'unknown'
