"""LINE order card: turn a filled form into a stored order intent. Sends nothing.

The card asks for a symbol, a lower buy price, an upper sell price and a
quantity in shares or in TWD. Both prices are triggers (owner's choice,
2026-12-15): nothing is sent until the price falls to the buy price; then a
limit buy at that price is sent. Only after shares fill, and the price rises to
the sell price, a limit sell for the filled shares is sent. An optional gain
percentage adds an OR condition (owner, 2026-12-15): the sell also fires once
the price is that many percent above the average fill price, whichever comes
first. Triggers are valid for the one target session. This module only
validates and normalises; execution is a separate, later step that must check
everything again with the broker's own data.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal, InvalidOperation

from app.trading.sizing import tick_for

LOT = 1000
LIMIT_RATE = Decimal("0.10")
CODE = re.compile(r"[0-9]{4,6}[A-Z]?")
MAX_SHARES = 999_000
VALIDATION_VERSION = 4


class IntentRejected(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Reference:
    """Previous session close for the symbol, and the session the band applies to."""
    symbol: str
    kind: str  # "STOCK" or "ETF"
    close: Decimal
    day: date


PRICE_TEXT = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,2})?")
SHARES_TEXT = re.compile(r"[0-9]{1,9}")
GAIN_TEXT = re.compile(r"[0-9]{1,2}(?:\.[0-9]{1,2})?")
MAX_GAIN_PCT = Decimal("20")  # Limit-down to limit-up in one session is about +22%.


def gain_target(base, pct, kind, day):
    """Lowest tick-grid price at least `pct` percent above `base`."""
    return _to_tick(base * (1 + pct / 100), kind, day, ROUND_CEILING)


def _gain(value):
    text = str(value if value is not None else "").strip()
    if not text:
        return None
    if not GAIN_TEXT.fullmatch(text):
        raise IntentRejected("invalid_gain_pct")
    pct = Decimal(text)
    if not Decimal("0") < pct <= MAX_GAIN_PCT:
        raise IntentRejected("invalid_gain_pct")
    return pct


def _money(value, code="invalid_price"):
    text = str(value).strip()
    if not PRICE_TEXT.fullmatch(text):  # ASCII only, bounded size: no exponents or odd digits.
        raise IntentRejected(code)
    try:
        number = Decimal(text)
    except (InvalidOperation, TypeError, ValueError):
        raise IntentRejected(code) from None
    if not number.is_finite() or number <= 0 or number.as_tuple().exponent < -2:
        raise IntentRejected(code)
    return number


def _to_tick(value, kind, day, rounding):
    tick = tick_for(value, kind, day)
    return (value / tick).to_integral_value(rounding=rounding) * tick


def price_band(reference):
    """Approximate limit-down / limit-up (±10% on the reference close, on the tick grid).

    Only a guide for the form; execution must use the broker's own band.
    """
    if reference.kind not in ("STOCK", "ETF"):
        raise IntentRejected("unsupported_instrument")
    close = _money(reference.close, "invalid_reference")
    up = _to_tick(close * (1 + LIMIT_RATE), reference.kind, reference.day, ROUND_FLOOR)
    down = _to_tick(close * (1 - LIMIT_RATE), reference.kind, reference.day, ROUND_CEILING)
    return down, up


def legs(shares):
    """Split shares into a regular-board part (whole lots) and an odd-lot part."""
    whole, odd = divmod(shares, LOT)
    out = []
    if whole:
        out.append({"board": "regular", "shares": whole * LOT})
    if odd:
        out.append({"board": "odd", "shares": odd})
    return out


def build(form, reference, *, max_notional):
    """Validate a submitted card and return the normalised intent (no side effects)."""
    if not isinstance(form, dict):
        raise IntentRejected("invalid_form")
    symbol = str(form.get("symbol", "")).strip().upper()
    if not CODE.fullmatch(symbol) or reference is None or reference.symbol != symbol:
        raise IntentRejected("invalid_symbol")
    buy = _money(form.get("buy_price"))
    sell = _money(form.get("sell_price"))
    gain = _gain(form.get("sell_gain_pct"))
    if not buy < sell:
        raise IntentRejected("sell_must_exceed_buy")
    down, up = price_band(reference)
    for price in (buy, sell):
        if price % tick_for(price, reference.kind, reference.day):
            raise IntentRejected("off_tick_grid")
    if not down <= buy <= up:
        raise IntentRejected("buy_outside_band")
    # The sell is placed after the buy fills, normally in the same session, so it
    # must fit today's band too. Execution re-checks it against the broker's band
    # for the day it is actually sent and holds it if it no longer fits.
    if not down <= sell <= up:
        raise IntentRejected("sell_outside_band")

    mode = form.get("quantity_mode")
    if mode == "shares":
        raw = str(form.get("quantity", "")).strip()
        if not SHARES_TEXT.fullmatch(raw):
            raise IntentRejected("invalid_quantity")
        shares = int(raw)
    elif mode == "amount":
        amount = _money(form.get("quantity"), "invalid_amount")
        shares = int((amount / buy).to_integral_value(rounding=ROUND_DOWN))
    else:
        raise IntentRejected("invalid_quantity_mode")
    if shares <= 0:
        raise IntentRejected("quantity_too_small")
    if shares > MAX_SHARES:
        raise IntentRejected("invalid_quantity")
    notional = buy * shares
    # The sell trigger sends sell * shares later; both orders must fit the per-order cap.
    if notional > max_notional or sell * shares > max_notional:
        raise IntentRejected("over_notional_per_order")

    return {
        "version": VALIDATION_VERSION,
        "symbol": symbol,
        "kind": reference.kind,
        "session": reference.day.isoformat(),
        "buy_price": f"{buy:.2f}",
        "sell_price": f"{sell:.2f}",
        "shares": shares,
        "notional": f"{notional:.2f}",
        "legs": legs(shares),
        "reference_close": f"{_money(reference.close, 'invalid_reference'):.2f}",
        "band": [f"{down:.2f}", f"{up:.2f}"],
        "mode": "price_trigger",
        "buy_trigger": "last_price_at_or_below_buy",
        "sell_rule": ("after_fill_last_price_at_or_above_sell_or_gain" if gain is not None
                      else "after_fill_last_price_at_or_above_sell"),
        # Percent above the average fill price; the sell fires at whichever target is hit first.
        "sell_gain_pct": None if gain is None else f"{gain:.2f}",
        # Target if the buy fills exactly at buy_price (shown on the card; execution uses the real fill).
        "gain_target_at_buy": None if gain is None else f"{gain_target(buy, gain, reference.kind, reference.day):.2f}",
        # Part of the fingerprint, so a changed cap invalidates an open confirmation.
        "max_notional": f"{Decimal(max_notional):.2f}",
    }


def fingerprint(intent):
    """Stable hash of the order contents; binds a confirmation to exactly this order."""
    return hashlib.sha256(json.dumps(intent, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
