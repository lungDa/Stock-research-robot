from datetime import date, datetime, timedelta

import pytest

from app.day_trader.entry_timer import (FixtureBarSource, NotAvailable, SparkBarSource, TimedBar, check)
from app.services.freshness import TAIPEI

DAY = datetime(2026, 12, 14, tzinfo=TAIPEI)


def bars(closes, highs=None, volume=1000):
    out = []
    for i, close in enumerate(closes):
        end = DAY.replace(hour=9, minute=5) + timedelta(minutes=5 * i)
        high = (highs[i] if highs else close + 0.5)
        out.append(TimedBar(end, close, high, close - 0.5, close, volume))
    return out


def at(h, m):
    return DAY.replace(hour=h, minute=m)


def test_orb_waits_for_range_and_closing_breakout():
    data = bars([100, 101, 100.5, 101.2, 102], highs=[100.5, 101.5, 101, 101.8, 102.5])
    assert check(data, symbol="2330.TW", now=at(9, 0))["state"] == "not_open"
    assert check(data, symbol="2330.TW", now=at(9, 12))["state"] == "waiting"
    waiting = check(data, symbol="2330.TW", now=at(9, 20))
    # 09:20 bar's wick went to 101.8 above the 101.5 range high but closed at 101.2.
    assert waiting["state"] == "waiting" and waiting["level"] == "101.5"
    hit = check(data, symbol="2330.TW", now=at(9, 25))
    assert hit["state"] == "triggered" and hit["trigger_close"] == 102
    assert hit["trigger_end"].endswith("09:25:00+08:00")
    again = check(data, symbol="2330.TW", now=at(9, 40))
    assert again["event_id"] == hit["event_id"]


def test_close_equal_to_level_does_not_trigger_and_bars_after_now_are_ignored():
    data = bars([100, 100, 100, 100.5, 103], highs=[100.5, 100.5, 100.5, 101, 103.5])
    assert check(data, symbol="X", now=at(9, 20))["state"] == "waiting"
    assert check(data, symbol="X", now=at(9, 24))["state"] == "waiting"  # 09:25 bar not complete


def test_level_setup_relative_volume_and_expiry():
    data = bars([99, 99.5, 100.2, 101])
    assert check(data, symbol="X", setup="level", level="100", now=at(9, 15))["state"] == "triggered"
    assert check(data, symbol="X", setup="level", level=None, now=at(9, 15))["state"] == "unavailable"
    quiet = check(data, symbol="X", setup="level", level="100", now=at(9, 25), min_relative_volume=1.5)
    assert quiet["state"] == "waiting"
    late = bars([99] * 50)
    assert check(late, symbol="X", setup="level", level="100", now=at(13, 10))["state"] == "expired"


@pytest.mark.parametrize("mutate,reason", [
    (lambda b: b[:1] + b[2:], "缺漏"),
    (lambda b: b[1:], "09:05"),
    (lambda b: b + [TimedBar(b[-1].end + timedelta(days=1), 1, 1, 1, 1, 1)], "跨日"),
    (lambda b: [TimedBar(b[0].end + timedelta(minutes=1), 1, 1, 1, 1, 1)] + b[1:], "對齊"),
    (lambda b: [TimedBar(b[0].end, 10, 9, 8, 10, 1)] + b[1:], "矛盾"),
])
def test_bad_data_is_unavailable_never_waiting(mutate, reason):
    r = check(mutate(bars([100, 100, 100, 100, 100])), symbol="X", now=at(9, 30))
    assert r["state"] == "unavailable" and reason in r["reason"] and r["data_valid"] is False


def test_bar_sources():
    with pytest.raises(NotAvailable):
        SparkBarSource().completed_bars("2330.TW", date(2026, 12, 14))
    data = bars([100, 101])
    assert FixtureBarSource(data).completed_bars("2330.TW", date(2026, 12, 14)) == data


def test_yesterdays_bars_are_not_todays_signal():
    data = bars([100, 101, 100.5, 101.2, 102], highs=[100.5, 101.5, 101, 101.8, 102.5])
    r = check(data, symbol="X", now=at(9, 40) + timedelta(days=3))
    assert r["state"] == "unavailable" and "今天" in r["reason"]
