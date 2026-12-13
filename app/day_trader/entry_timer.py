"""Entry Timer: the first completed 5-minute bar that CLOSES above a level.

Idea adapted from Jakeschincariol/day-trader-skill (MIT) trader-entry, for the
Taiwan session (09:00-13:30). Bars are keyed by their END time, like replay.py:
the opening range is the bars ending 09:05, 09:10 and 09:15, and the first bar
that can trigger ends 09:20. Pure function: it reads bars it is given, returns
a signal with a stable event id, and never sizes or places anything. A trigger
still has to pass plan_trade() and execute_plan().
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from math import isfinite
from typing import Protocol

from app.services.freshness import TAIPEI

INTERVAL = timedelta(minutes=5)
FIRST_END = time(9, 5)
LAST_END = time(13, 30)
ORB_BARS = 3
DEFAULT_EXPIRY = time(13, 0)


@dataclass(frozen=True)
class TimedBar:
    end: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


class NotAvailable(RuntimeError):
    """No licensed live bars; never to be read as an empty or quiet market."""


class BarSource(Protocol):
    def completed_bars(self, symbol: str, trade_date: date) -> list[TimedBar]:
        ...


class SparkBarSource:
    """Yuanta SPARK 5-minute bars. Not wired until a live login is verified."""

    def completed_bars(self, symbol, trade_date):
        raise NotAvailable("元大 SPARK 即時行情尚未登入驗證，Entry Timer 不使用免費延遲行情代替")


class FixtureBarSource:
    def __init__(self, bars):
        self._bars = list(bars)

    def completed_bars(self, symbol, trade_date):
        return [b for b in self._bars if b.end.astimezone(TAIPEI).date() == trade_date]


def _result(state, symbol, setup, now, reason, **extra):
    return {"symbol": symbol, "setup": setup, "state": state, "reason": reason,
            "checked_at": now.astimezone(TAIPEI).isoformat(timespec="seconds"), **extra}


def _validate(bars, now):
    """Completed, same-day, aligned, consecutive bars ending no later than now."""
    day = None
    checked = []
    for bar in bars:
        if not isinstance(bar, TimedBar) or bar.end.utcoffset() is None:
            raise ValueError("K棒需有時區")
        end = bar.end.astimezone(TAIPEI)
        values = (bar.open, bar.high, bar.low, bar.close, bar.volume)
        if any(type(v) not in (int, float) or not isfinite(v) for v in values):
            raise ValueError("K棒數值無效")
        if min(bar.open, bar.high, bar.low, bar.close) <= 0 or bar.volume < 0:
            raise ValueError("K棒數值無效")
        if bar.low > min(bar.open, bar.close) or bar.high < max(bar.open, bar.close):
            raise ValueError("K棒高低價矛盾")
        if end.minute % 5 or end.second or end.microsecond or not FIRST_END <= end.time() <= LAST_END:
            raise ValueError("K棒結束時間未對齊五分鐘或不在盤中")
        day = day or end.date()
        if end.date() != day:
            raise ValueError("K棒跨日")
        if day != now.date():
            raise ValueError("K棒不是今天的資料")
        if end > now:
            continue  # not completed yet
        if checked and end - checked[-1].end != INTERVAL:
            raise ValueError("K棒缺漏或重複")
        if not checked and end.time() != FIRST_END:
            raise ValueError("缺少 09:05 第一根K棒")
        checked.append(TimedBar(end, *values))
    return checked


def check(bars, *, symbol, setup="orb", now, level=None, expires_at=DEFAULT_EXPIRY, min_relative_volume=None):
    """Return not_open, waiting, triggered, expired or unavailable for one session.

    setup "orb": level = high of the 09:05-09:15 bars. setup "level": caller's
    price, e.g. a 20-day high. Triggered means a completed bar CLOSED strictly
    above the level; a wick through it does not count. Re-checking after a
    trigger returns the same event_id, so a consumer can store it once.
    """
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if setup not in ("orb", "level"):
        raise ValueError("setup must be orb or level")
    local = now.astimezone(TAIPEI)
    if setup == "level":
        try:
            level = Decimal(str(level))
        except (InvalidOperation, TypeError, ValueError):
            return _result("unavailable", symbol, setup, now, "level 模式需要合法價位")
        if not level.is_finite() or level <= 0:
            return _result("unavailable", symbol, setup, now, "level 模式需要合法價位")
    if local.time() < FIRST_END:
        return _result("not_open", symbol, setup, now, "尚未有完成的K棒")
    try:
        done = _validate(bars, local)
    except ValueError as exc:
        return _result("unavailable", symbol, setup, now, str(exc), data_valid=False)
    if not done:
        return _result("unavailable", symbol, setup, now, "沒有已完成的K棒", data_valid=False)
    if setup == "orb":
        if len(done) < ORB_BARS:
            return _result("waiting", symbol, setup, now, "開盤區間（09:00–09:15）尚未完成")
        level = Decimal(str(max(b.high for b in done[:ORB_BARS])))
        candidates = done[ORB_BARS:]
    else:
        candidates = done
    average_volume = None
    for i, bar in enumerate(candidates):
        if bar.end.time() > expires_at:
            break
        if Decimal(str(bar.close)) > level:
            prior = (done[:ORB_BARS] + candidates[:i]) if setup == "orb" else candidates[:i]
            if min_relative_volume is not None:
                average_volume = (sum(b.volume for b in prior) / len(prior)) if prior else None
                if not average_volume or bar.volume < min_relative_volume * average_volume:
                    continue
            day = bar.end.date().isoformat()
            return _result("triggered", symbol, setup, now, "完成K棒收盤站上關鍵價",
                           level=str(level), trigger_end=bar.end.isoformat(), trigger_close=bar.close,
                           event_id=f"{symbol}|{day}|{setup}|{level}|{bar.end:%H%M}", data_valid=True)
    last = done[-1]
    if local.time() >= expires_at or last.end.time() >= expires_at:
        return _result("expired", symbol, setup, now, f"{expires_at:%H:%M} 前未出現收盤突破", level=str(level))
    gap = level - Decimal(str(last.close))
    return _result("waiting", symbol, setup, now, "尚未收盤突破", level=str(level),
                   last_close=last.close, distance=str(gap),
                   distance_pct=str((gap / level * 100).quantize(Decimal("0.01"))), data_valid=True)
