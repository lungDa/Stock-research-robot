"""Single-owner, fail-closed SPARK watchlist quote session. No login or send path."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import re

from app.day_trader.yuanta_readiness import YuantaReadiness
from app.db import get
from app.services.accounts import can_use_personal
from app.services.freshness import TAIPEI
from app.services.price_alerts import (
    MAX_ALERTS, MAX_QUOTE_AGE, Quote, SYMBOL, _price, evaluate_crossing, list_rules,
)
from app.services.trading_calendar import session

MARKETS = {"TWSE": "TW", "TWOTC": "TWO"}
SUFFIXES = {suffix: market for market, suffix in MARKETS.items()}
SCOPE_TTL = timedelta(seconds=15)


@dataclass(frozen=True)
class Crossing:
    symbol: str
    direction: str
    price: str
    threshold: str
    exchange_at: datetime


class SparkWatchlistPort:
    """Narrow wrapper for an isolated, already logged-in SPARK SDK connection."""

    def __init__(self, sdk, account, make_instrument_list, close_connection):
        self._sdk = sdk
        self._account = account
        self._make_list = make_instrument_list
        self._close = close_connection

    def _instruments(self, symbols):
        if not 0 < len(symbols) <= MAX_ALERTS or any(not SYMBOL.fullmatch(s) for s in symbols):
            raise ValueError("Invalid SPARK watchlist subscription scope")
        return self._make_list(tuple((SUFFIXES[suffix], code)
                                    for code, suffix in (s.split(".") for s in symbols)))

    def subscribe(self, symbols):
        return bool(self._sdk.SubscribeWatchlistAll(self._account, self._instruments(symbols)))

    def unsubscribe(self, symbols):
        return bool(self._sdk.UnSubscribeWatchlistAll(self._account, self._instruments(symbols)))

    def close(self):
        self._close()


def spark_trade(mark, operation, payload, *, exchange_day, regular_trade):
    """Map documented Flag29 only. Date and real regular-lot status must be verified upstream."""
    if (mark != 2 or operation != "SubscribeWatchlistAll"
            or type(exchange_day) is not date or regular_trade is not True):
        return None
    try:
        if str(payload.IndexFlag) != "IndexFlag29":
            return None
        suffix = MARKETS.get(str(payload.MarketType))
        symbol = f"{payload.StkCode}.{suffix}"
        if not suffix or not SYMBOL.fullmatch(symbol):
            return None
        deal = payload.IndexFlag_29
        clock = deal.Time
        ms = int(clock.ushtMSec)
        if not 0 <= ms < 1000 or (int(deal.Vol) & 0x7fffffff) == 0:
            return None
        exchange_at = datetime.combine(exchange_day, time(
            int(clock.bytHour), int(clock.bytMin), int(clock.bytSec), ms * 1000,
        ), TAIPEI)
        return Quote(symbol, _price(str(deal.Deal)), exchange_at, "yuanta_spark", True)
    except (ValueError, TypeError, AttributeError, ArithmeticError):
        return None


class WatchlistQuoteSession:
    """Run on one serialized event loop; never route callbacks from an obsolete connection."""

    def __init__(self, owner, readiness, port, *, rules=list_rules, eligible=can_use_personal, read=get):
        if not isinstance(owner, str) or not re.fullmatch(r"U[0-9a-fA-F]{32}", owner):
            raise ValueError("An explicit personal LINE user ID is required")
        if not isinstance(readiness, YuantaReadiness) or not all(value is True for value in (
            readiness.application_approved, readiness.market_data_entitled, readiness.sdk_verified,
            readiness.runtime_verified, readiness.credentials_configured,
        )):
            raise PermissionError("SPARK market-data readiness not verified")
        self.owner, self.port = owner, port
        self._rules, self._eligible, self._read = rules, eligible, read
        self._active, self._previous = {}, {}
        self._expires = None
        self._session_day = None
        self.closed = False

    @property
    def symbols(self):
        return frozenset(self._active)

    def close(self):
        if not self.closed:
            self.closed = True
            self._active.clear()
            self._previous.clear()
            self._expires = None
            self._session_day = None
            self.port.close()

    def _market_open(self, now):
        if not isinstance(now, datetime) or now.utcoffset() is None:
            return False
        local = now.astimezone(TAIPEI)
        return time(9) <= local.time() <= time(13, 30) and session(local.date(), self._read) is True

    def refresh(self, now):
        """Refresh from the current watchlist intersection, never from market/catalog scans."""
        if self.closed:
            return
        try:
            desired = {}
            if self._market_open(now) and self._eligible(self.owner):
                desired = {s: dict(rule) for s, rule in self._rules(self.owner).items()
                           if SYMBOL.fullmatch(s) and isinstance(rule, dict)
                           and ("upper" in rule or "lower" in rule)}
            if len(desired) > MAX_ALERTS:
                raise ValueError("Watchlist price alert limit exceeded")
            removed = tuple(sorted(self.symbols - desired.keys()))
            added = tuple(sorted(desired.keys() - self.symbols))
            if removed and self.port.unsubscribe(removed) is not True:
                raise RuntimeError("SPARK did not accept unsubscribe")
            if added and self.port.subscribe(added) is not True:
                raise RuntimeError("SPARK did not accept subscribe")
            self._previous = {s: q for s, q in self._previous.items()
                              if s in desired and self._expires is not None and now < self._expires
                              and self._active.get(s) == desired[s]}
            self._active = desired
            self._expires = now + SCOPE_TTL if desired else None
            self._session_day = now.astimezone(TAIPEI).date() if desired else None
        except Exception:
            self.close()
            raise

    def on_spark(self, mark, operation, payload, *, exchange_day, regular_trade, now):
        quote = spark_trade(mark, operation, payload, exchange_day=exchange_day, regular_trade=regular_trade)
        return self.on_quote(quote, now=now)

    def on_quote(self, quote, *, now):
        """Return a candidate only. No persistence, LINE push or order execution."""
        if (self.closed or not self._expires or not isinstance(now, datetime) or now.utcoffset() is None
                or now >= self._expires or now.astimezone(TAIPEI).date() != self._session_day
                or not isinstance(quote, Quote)
                or quote.symbol not in self._active or quote.source != "yuanta_spark"
                or quote.realtime_verified is not True or not isinstance(quote.exchange_at, datetime)
                or quote.exchange_at.utcoffset() is None
                or not timedelta(0) <= now - quote.exchange_at <= MAX_QUOTE_AGE):
            return None
        try:
            _price(quote.price)
        except ValueError:
            return None
        previous = self._previous.get(quote.symbol)
        if previous is not None and quote.exchange_at <= previous.exchange_at:
            return None
        self._previous[quote.symbol] = quote
        rule = self._active[quote.symbol]
        # Reuse the calendar proof from the latest refresh rather than querying the DB per tick.
        calendar_proof = {self._session_day.isoformat(): True}
        direction = evaluate_crossing(rule, previous, quote, now=now, read=lambda *_: calendar_proof)
        if direction:
            # Refuse candidates even within the refresh interval if the user removed/edited the rule.
            try:
                still_current = self._eligible(self.owner) and self._rules(self.owner).get(quote.symbol) == rule
            except Exception:
                self.close()
                raise
            if not still_current:
                self._previous.pop(quote.symbol, None)
                return None
            return Crossing(quote.symbol, direction, quote.price, rule[direction], quote.exchange_at)
        return None
