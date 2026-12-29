"""LINE order card: turn a filled form into a stored order intent. Sends nothing.

The card asks for a symbol, a lower buy price, an upper sell price and a
quantity in shares or in TWD. Execution (app.trading.live_executor, owner's
choices of 2026-12-16): on the target session a resting limit ROD buy at the
buy price; from the next session on, every session, a resting limit ROD sell at
min(sell price, gain% above the average fill) until sold or cancelled. Either
target may be left empty, never both. This
module only validates and normalises; execution checks everything again with
the broker's own data.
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
VALIDATION_VERSION = 5
# Buy rules of live orders, stored in the signed payload. A rule's name and meaning never change
# once used; a new rule gets a new name, and the card must ask for it by name (app.api.trade).
# session_day: buy on the order's session only (owner's rule of 2026-12-16).
# until_filled: unfilled shares are placed again every session until bought in full or cancelled
# (owner, 2026-12-17). Orders confirmed before the field existed: live_executor.buy_rule.
BUY_RULE_SESSION_DAY = "session_day"
BUY_RULE_UNTIL_FILLED = "until_filled"
BUY_RULES = frozenset({BUY_RULE_SESSION_DAY, BUY_RULE_UNTIL_FILLED})
DEFAULT_BUY_RULE = BUY_RULE_UNTIL_FILLED   # What new cards offer.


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
    raw_sell = form.get("sell_price")
    sell = None if raw_sell is None or not str(raw_sell).strip() else _money(raw_sell)
    gain = _gain(form.get("sell_gain_pct"))
    if sell is None and gain is None:
        raise IntentRejected("sell_target_missing")
    if sell is not None and not buy < sell:
        raise IntentRejected("sell_must_exceed_buy")
    down, up = price_band(reference)
    for price in (buy, sell):
        if price is not None and price % tick_for(price, reference.kind, reference.day):
            raise IntentRejected("off_tick_grid")
    # Below limit-down the order waits (owner, 2026-12-29): the executor sends nothing on a day the
    # price is outside the broker's band and says so. Above limit-up is most likely a typing error.
    if buy > up:
        raise IntentRejected("buy_above_band")
    # Sells start on a later session (owner, 2026-12-16), so the sell price is not
    # tied to this session's band; execution skips a day whose limit-up is below it.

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
    # Target if the buy fills exactly at buy_price; a limit buy never fills higher, so nor is the real target.
    at_buy = None if gain is None else gain_target(buy, gain, reference.kind, reference.day)
    # The sell trigger sends its price * shares later; both orders must fit the per-order cap.
    if notional > max_notional or (at_buy if sell is None else sell) * shares > max_notional:
        raise IntentRejected("over_notional_per_order")

    return {
        "version": VALIDATION_VERSION,
        "symbol": symbol,
        "kind": reference.kind,
        "session": reference.day.isoformat(),
        "buy_price": f"{buy:.2f}",
        "sell_price": None if sell is None else f"{sell:.2f}",  # None: gain only.
        "shares": shares,
        "notional": f"{notional:.2f}",
        "legs": legs(shares),
        "reference_close": f"{_money(reference.close, 'invalid_reference'):.2f}",
        "band": [f"{down:.2f}", f"{up:.2f}"],
        "mode": "price_trigger",
        "buy_trigger": "last_price_at_or_below_buy",
        "buy_waits": buy < down,  # Not sendable at this band; the card must say so.
        "sell_rule": ("after_fill_last_price_at_or_above_gain" if sell is None
                      else "after_fill_last_price_at_or_above_sell_or_gain" if gain is not None
                      else "after_fill_last_price_at_or_above_sell"),
        # Percent above the average fill price; the sell fires at whichever target is hit first.
        "sell_gain_pct": None if gain is None else f"{gain:.2f}",
        # Shown on the card; execution uses the real fill.
        "gain_target_at_buy": None if at_buy is None else f"{at_buy:.2f}",
        # Part of the fingerprint, so a changed cap invalidates an open confirmation.
        "max_notional": f"{Decimal(max_notional):.2f}",
    }


def fingerprint(intent):
    """Stable hash of the order contents; binds a confirmation to exactly this order."""
    return hashlib.sha256(json.dumps(intent, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
