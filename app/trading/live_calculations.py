"""Pure helpers of the live executor: number parsing, report fields, positions and buy rules.

No I/O, no ledger writes, no broker calls. Moved unchanged out of live_executor.py
(2026-12-21, first step of the split planned in plans/2026-12-18-交易執行器拆分評估.md);
live_executor re-exports every name, so old imports keep working.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from app.trading.order_intents import BUY_RULE_SESSION_DAY, BUY_RULES
from app.services.freshness import TAIPEI


def _dec(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() else None


def _int(value):
    """A whole number, or None (bools, fractions and text that is not a whole number are refused)."""
    if isinstance(value, bool) or value is None:
        return None
    number = _dec(value)
    if number is None or number != number.to_integral_value():
        return None
    return int(number)


def _yuanta_date(value):
    try:
        return date(int(value["ushtYear"]), int(value["bytMon"]), int(value["bytDay"]))
    except (KeyError, TypeError, ValueError):
        return None


def _trade_day(value):
    try:
        return datetime.fromisoformat(str(value)).astimezone(TAIPEI).date()
    except (TypeError, ValueError):
        return None


# enumMarketType (SDK manual): TWSE 1, TWOTC 2, TWSEODD 5, TWOTCODD 6; reports carry the name.
MARKETS = {"TW": {"TWSE", "TWSEODD", "1", "5"}, "TWO": {"TWOTC", "TWOTCODD", "2", "6"}}


def basket_matches(reported, request_id):
    """Only for orders without a number yet: exactly our id (letter case aside). Nothing looser."""
    return bool(reported) and reported.lower() == request_id.lower()


def basket_shape(reported, request_id):
    """A value-free label for how a reported BasketNo relates to ours (for the run summary)."""
    if not reported:
        return "empty"
    if reported == request_id:
        return "equal"
    if reported.lower() == request_id.lower():
        return "case"
    if request_id.lower().startswith(reported.lower()):
        return f"prefix{len(reported)}"
    return f"other{len(reported)}"


def market_ok(value, market):
    return str(value if value is not None else "").strip().upper() in MARKETS.get(market, set())


def money(value):
    return f"{Decimal(value):,.2f}".rstrip("0").rstrip(".")


def position(orders):
    """(bought, cost, sold) from settled order rows."""
    settled = [o for o in orders if o.state == "closed"]
    bought = sum(o.filled for o in settled if o.side == "buy")
    cost = sum((Decimal(o.filled_value) for o in settled if o.side == "buy"), Decimal("0"))
    sold = sum(o.filled for o in settled if o.side == "sell")
    return bought, cost, sold


NOT_SENT_CODES = ("halted", "orders_disabled")  # Stopped before the SDK call (see Executor.send).


def reached_broker(order):
    """True unless the order was stopped before the SDK call. A refusal from Yuanta still counts
    toward the day's limits: the order was sent (the owner's limit counts sends, 2026-12-18)."""
    if order.state != "rejected":
        return True
    code = order.code or ""
    return bool(code) and not code.startswith("pre_") and code not in NOT_SENT_CODES


def position_problem(intent, bought, sold):
    """'' when 0 <= sold <= bought <= the shares the order was confirmed for, else what is off."""
    total = sum(int(leg["shares"]) for leg in intent["legs"])
    if bought < 0 or sold < 0:
        return "negative"
    if bought > total:
        return "over_bought"
    if sold > bought:
        return "over_sold"
    return ""


def buy_stop(orders):
    """Why buying must not go on, from the order rows: refused or failed at Yuanta, or deleted in the App."""
    for o in orders:
        if o.side != "buy":
            continue
        if o.report_status == 10 or (o.state == "rejected" and o.code and not o.code.startswith("pre_")
                                     and o.code not in ("halted", "orders_disabled")):
            return "buy_rejected"
        if o.report_status == 30 and not o.cancel_state:
            return "buy_deleted_at_broker"
    return ""


def buy_rule(row, intent):
    """The buy rule the owner confirmed this order under, or None when it is not one we know.

    BUY_RULE_UNTIL_FILLED: unfilled shares are placed again every session. BUY_RULE_SESSION_DAY:
    the order's session only (09:00-13:20); unfilled at that close, the buying ends. A field that
    is present but not a known name (null included) is None: the caller freezes. Orders signed
    before cards stored the field cannot prove which card text the owner saw, so they keep the
    session-only rule (owner's choice, 2026-12-18): never more buying than certainly confirmed."""
    if "buy_rule" not in intent:
        return BUY_RULE_SESSION_DAY
    rule = intent["buy_rule"]
    return rule if isinstance(rule, str) and rule in BUY_RULES else None


def buy_left(intent, orders, rule, today=None):
    """Per board, the shares the intent still has to buy: its leg minus settled buy fills on that board.

    None at all once a buy order was refused or failed at Yuanta, or deleted in the App (see buy_stop),
    and none after the order's session for an order confirmed under the session-only rule."""
    left = {}
    session_only = rule == BUY_RULE_SESSION_DAY and (today is None or today.isoformat() != intent["session"])
    if buy_stop(orders) or session_only or rule not in BUY_RULES:
        return {leg["board"]: 0 for leg in intent["legs"]}  # Stop buying.
    for leg in intent["legs"]:
        filled = sum(o.filled for o in orders if o.state == "closed" and o.side == "buy" and o.board == leg["board"])
        left[leg["board"]] = max(0, int(leg["shares"]) - filled)
    return left
