"""Validation for Yuanta SPARK stock orders. Pure Python: places nothing.

This module only turns an order request into the exact SendStockOrder fields
after strict checks. Sending is a separate, explicitly enabled step; nothing
here talks to the SDK or the network.

Field meanings follow Yuanta's SendStockOrder_IO_Spec (DLL v2.2026.1203.0):
APCode 0 regular / 4 intraday odd lot, TradeKind 0 new / 3 change quantity /
4 cancel / 7 change price, OrderType "0" cash, PriceFlag " " limit,
Time_in_force "0" ROD. Two points are NOT stated by the spec and must be
confirmed in UAT before production use (see UNCONFIRMED):
  * the OrderQty unit on the regular board (lots of 1000 shares; Yuanta's own
    sample YSendOrder.py sends APCode 0, OrderQty 3 for 2885 at 35), and
  * whether a change-quantity order carries the quantity to cancel
    (assumed) or the quantity that should remain.
"""
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation

from app.trading.sizing import on_tick_grid
from app.services.freshness import TAIPEI

LOT = 1000
ACTIONS = {"new": 0, "change_qty": 3, "cancel": 4, "change_price": 7}
BOARDS = {"regular": 0, "odd": 4}
SIDES = {"buy": "B", "sell": "S"}
SYMBOL = re.compile(r"[0-9]{4,6}[A-Z]?")
ORDER_NO = re.compile(r"[0-9A-Za-z]{5}")
REQUEST_ID = re.compile(r"[0-9a-f]{20}")
TRADING_WINDOW = (time(9, 0), time(13, 25))
UNCONFIRMED = ("regular_qty_unit_lots", "change_qty_means_cancel_amount")


def required_confirmations(request):
    """The unconfirmed contract points this request depends on."""
    needed = []
    if getattr(request, "board", "") == "regular" and getattr(request, "action", "") in ("new", "change_qty"):
        needed.append("regular_qty_unit_lots")
    if getattr(request, "action", "") == "change_qty":
        needed.append("change_qty_means_cancel_amount")
    return needed


class OrderRejected(ValueError):
    """A refused order. code is safe to log; it never holds order details."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class OrderNotSent(OrderRejected):
    """A failure before the SDK order call (quote read, lost session, rate-limit wait).

    Nothing reached the broker, so it does not count toward the day's limits and needs no
    reconciliation. code is a fixed phrase, safe to log."""


class OrderHalted(Exception):
    """The caller's last check (right before the SDK call) said stop. Nothing was sent."""


@dataclass(frozen=True)
class OrderLimits:
    max_shares_per_order: int = 1000
    max_notional_per_order: Decimal = Decimal("50000")
    max_orders_per_day: int = 5
    max_notional_per_day: Decimal = Decimal("100000")

    @classmethod
    def from_env(cls, env):
        def positive(name, default, kind):
            raw = env.get(name, "").strip()
            if not raw:
                return default
            try:
                value = kind(raw)
            except (InvalidOperation, ValueError):
                raise OrderRejected("invalid_limit") from None
            if (kind is Decimal and not value.is_finite()) or value <= 0:
                raise OrderRejected("invalid_limit")
            return value

        base = cls()
        return cls(
            max_shares_per_order=positive("SPARK_MAX_SHARES_PER_ORDER", base.max_shares_per_order, int),
            max_notional_per_order=positive("SPARK_MAX_NOTIONAL_PER_ORDER", base.max_notional_per_order, Decimal),
            max_orders_per_day=positive("SPARK_MAX_ORDERS_PER_DAY", base.max_orders_per_day, int),
            max_notional_per_day=positive("SPARK_MAX_NOTIONAL_PER_DAY", base.max_notional_per_day, Decimal),
        )

    @classmethod
    def required_from_env(cls, env, names=None):
        """Limits that must all be set (no defaults): a missing or blank one is ``limits_not_set``,
        a bad one ``invalid_limit``. Real buys use this (owner, 2026-12-18: no limit, no buying)."""
        names = BUY_LIMIT_VARS if names is None else names
        values = [str(env.get(name, "") or "").strip() for name in names]
        if not all(values):
            raise OrderRejected("limits_not_set")
        return cls(max_shares_per_order=_positive(values[0], int),
                   max_notional_per_order=_positive(values[1], Decimal),
                   max_orders_per_day=_positive(values[2], int),
                   max_notional_per_day=_positive(values[3], Decimal))


BUY_LIMIT_VARS = ("SPARK_MAX_SHARES_PER_ORDER", "SPARK_MAX_NOTIONAL_PER_ORDER",
                  "SPARK_MAX_ORDERS_PER_DAY", "SPARK_MAX_NOTIONAL_PER_DAY")
SELL_LIMIT_VARS = ("SPARK_MAX_SELL_SHARES_PER_ORDER", "SPARK_MAX_SELL_NOTIONAL_PER_ORDER",
                   "SPARK_MAX_SELL_ORDERS_PER_DAY", "SPARK_MAX_SELL_NOTIONAL_PER_DAY")
# Sells with no sell limits set: the caller caps every sell by the position it came from
# (shares actually bought for that order and not yet sold, broker's sellable count). These
# numbers are a system backstop far above any real use (999,000 shares or 1e9 TWD per order,
# 200 sells or 1e11 TWD a day, sells counted on their own): the position is what limits a sell.
POSITION_ONLY = OrderLimits(max_shares_per_order=999_000, max_notional_per_order=Decimal("1000000000"),
                            max_orders_per_day=200, max_notional_per_day=Decimal("100000000000"))


def _positive(raw, kind):
    try:
        value = kind(raw)
    except (InvalidOperation, ValueError):
        raise OrderRejected("invalid_limit") from None
    if (kind is Decimal and not value.is_finite()) or value <= 0:
        raise OrderRejected("invalid_limit")
    return value


def sell_limits_from_env(env):
    """("position_only", POSITION_ONLY) when no sell limit is set, ("explicit", limits) when all
    four are; a partial set is ``sell_limits_incomplete`` and a bad value ``invalid_limit``, so
    nobody loses the money caps by deleting only some of them."""
    values = [str(env.get(name, "") or "").strip() for name in SELL_LIMIT_VARS]
    if not any(values):
        return "position_only", POSITION_ONLY
    if not all(values):
        raise OrderRejected("sell_limits_incomplete")
    return "explicit", OrderLimits.required_from_env(env, SELL_LIMIT_VARS)


@dataclass(frozen=True)
class DayUsage:
    """Orders already sent today and their limit notional (from the ledger)."""
    orders: int = 0
    notional: Decimal = Decimal("0")


@dataclass(frozen=True)
class Instrument:
    """Trusted metadata for one symbol (from the SDK stock list, not from the request)."""
    symbol: str
    kind: str  # "STOCK" or "ETF"; anything else is refused.


@dataclass(frozen=True)
class PriceBand:
    """Today's limit-down and limit-up prices for one symbol."""
    symbol: str
    day: date
    down: Decimal
    up: Decimal


@dataclass(frozen=True)
class OriginalOrder:
    """Trusted snapshot of the order to change, read from today's broker report."""
    order_no: str
    trade_date: date
    account: str
    symbol: str
    side: str
    board: str
    remaining_shares: int
    price: Decimal


@dataclass(frozen=True)
class OrderRequest:
    action: str
    symbol: str
    side: str
    board: str = "regular"
    shares: int = 0
    price: Decimal | None = None
    order_no: str = ""
    trade_date: date | None = None
    request_id: str = ""


def new_request_id():
    """20 hex characters; travels in BasketNo so broker reports can be matched."""
    return secrets.token_hex(10)


def _decimal(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise OrderRejected("invalid_price") from None
    if not number.is_finite() or number <= 0 or number.as_tuple().exponent < -2:
        raise OrderRejected("invalid_price")
    return number


def confirmation_text(request):
    """The exact text a person must type to approve this request."""
    parts = [request.action.upper(), request.side.upper(), request.symbol, request.board.upper()]
    if request.shares:
        parts.append(f"{request.shares}SH")
    if request.price is not None:
        parts.append(f"@{_decimal(request.price):.2f}")
    if request.order_no:
        parts.append(f"#{request.order_no}")
    return " ".join(parts)


def _check_usage(usage):
    if (type(usage.orders) is not int or usage.orders < 0 or not isinstance(usage.notional, Decimal)
            or not usage.notional.is_finite() or usage.notional < 0):
        raise OrderRejected("invalid_usage")


def validate(request, *, limits, band, usage, now, account, instrument, trading_day,
             original=None, production=False, confirmed=frozenset()):
    """Return (SendStockOrder fields, added notional) for request, or raise OrderRejected.

    trading_day is the exchange calendar's answer for today; original is the
    broker's own record of the order being changed (required for amendments).
    """
    if production and not set(required_confirmations(request)) <= set(confirmed):
        raise OrderRejected("unconfirmed_contract")
    if request.action not in ACTIONS:
        raise OrderRejected("invalid_action")
    if request.side not in SIDES:
        raise OrderRejected("invalid_side")
    if request.board not in BOARDS:
        raise OrderRejected("invalid_board")
    if not isinstance(request.symbol, str) or not SYMBOL.fullmatch(request.symbol):
        raise OrderRejected("invalid_symbol")
    if not REQUEST_ID.fullmatch(request.request_id or ""):
        raise OrderRejected("invalid_request_id")
    if instrument is None or instrument.symbol != request.symbol or instrument.kind not in ("STOCK", "ETF"):
        raise OrderRejected("unsupported_instrument")
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise OrderRejected("naive_time")
    _check_usage(usage)
    local = now.astimezone(TAIPEI)
    today = local.date()
    if trading_day is not True or local.weekday() >= 5 or not TRADING_WINDOW[0] <= local.time() < TRADING_WINDOW[1]:
        raise OrderRejected("outside_trading_window")

    fields = {
        "Account": account,
        "APCode": BOARDS[request.board],
        "TradeKind": ACTIONS[request.action],
        "OrderType": "0",
        "StkCode": request.symbol,
        "BuySell": SIDES[request.side],
        "PriceFlag": " ",
        "Price": 0.0,
        "OrderQty": 0,
        "Time_in_force": "0",
        "BasketNo": request.request_id,
        "OrderNo": "",
        "TradeDate": today.strftime("%Y/%m/%d"),
    }

    if request.action == "new":
        if request.order_no or request.trade_date is not None or original is not None:
            raise OrderRejected("new_order_with_order_id")
    else:
        if not isinstance(request.order_no, str) or not ORDER_NO.fullmatch(request.order_no):
            raise OrderRejected("invalid_order_no")
        if request.trade_date != today:
            raise OrderRejected("not_todays_order")
        if original is None:
            raise OrderRejected("original_order_required")
        if (original.order_no != request.order_no or original.trade_date != today or original.account != account
                or original.symbol != request.symbol or original.side != request.side
                or original.board != request.board):
            raise OrderRejected("original_order_mismatch")
        if type(original.remaining_shares) is not int or original.remaining_shares <= 0:
            raise OrderRejected("nothing_left_to_change")
        if request.board == "odd" and request.action == "change_price":
            raise OrderRejected("odd_lot_price_change_not_allowed")
        fields["OrderNo"] = request.order_no

    if request.action in ("new", "change_qty"):
        shares = request.shares
        if type(shares) is not int or shares <= 0:
            raise OrderRejected("invalid_quantity")
        if request.board == "regular" and shares % LOT:
            raise OrderRejected("regular_board_needs_whole_lots")
        if request.board == "odd" and shares >= LOT:
            raise OrderRejected("odd_lot_must_be_under_1000")
        if shares > limits.max_shares_per_order:
            raise OrderRejected("over_shares_per_order")
        if request.action == "change_qty" and shares > original.remaining_shares:
            raise OrderRejected("change_exceeds_remaining")
        fields["OrderQty"] = shares // LOT if request.board == "regular" else shares
    elif request.shares:
        raise OrderRejected("unexpected_quantity")

    added = Decimal("0")
    if request.action in ("new", "change_price"):
        if request.price is None:
            raise OrderRejected("limit_price_required")
        price = _decimal(request.price)
        if band is None or band.symbol != request.symbol or band.day != today:
            raise OrderRejected("stale_price_band")
        if not band.down <= price <= band.up:
            raise OrderRejected("outside_price_band")
        if not on_tick_grid(price, instrument.kind, today):
            raise OrderRejected("off_tick_grid")
        fields["Price"] = float(price)
        if request.action == "new":
            exposure, added = price * request.shares, price * request.shares
        else:
            if original.remaining_shares > limits.max_shares_per_order:
                raise OrderRejected("over_shares_per_order")
            exposure = price * original.remaining_shares
            added = max(Decimal("0"), (price - _decimal(original.price)) * original.remaining_shares)
        if exposure > limits.max_notional_per_order:
            raise OrderRejected("over_notional_per_order")
    elif request.price is not None:
        raise OrderRejected("unexpected_price")

    if request.action == "new" and usage.orders + 1 > limits.max_orders_per_day:
        raise OrderRejected("over_orders_per_day")
    if added > 0 and usage.notional + added > limits.max_notional_per_day:
        raise OrderRejected("over_notional_per_day")
    return fields, added
