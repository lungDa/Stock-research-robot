"""Total cost the system has at risk, for the owner's holding cap (owner, 2026-12-31).

The realized-loss breakers cannot see a falling holding: sells are only ever placed above the
buy price, so a crash realizes nothing. This cap bounds what can build up instead: a new buy
goes out only while (cost of shares still held) + (buys that may still fill) + (this buy) stays
at or below MAX_HOLDING_COST. Sells, cancels and settlement never pass through here.

Cost is price x shares without fees, the same figure as the card's amount and the order limits.
Pure functions over ledger rows; no I/O.
"""
import json
from collections import defaultdict
from decimal import Decimal

from app.trading.live_reconciliation import TERMINAL_STATUS

MAX_HOLDING_COST = Decimal("100000")
OPEN_STATES = ("submitting", "accepted", "unknown")
LIVE = ("armed", "active", "holding", "cancel_requested")


def _held(orders):
    """(shares, cost) one intent may hold. Settled sells release cost pro rata (sells of a day come
    before its buys: only shares of earlier sessions are sold). A buy not settled counts in full
    while it may still fill; a sell not settled releases nothing."""
    shares, cost = 0, Decimal(0)
    for day in sorted({o.trade_date for o in orders}):
        todays = [o for o in orders if o.trade_date == day]
        sold = sum(o.filled for o in todays if o.side == "sell" and o.state == "closed")
        if sold and shares:
            sold = min(sold, shares)
            cost -= cost * sold / shares
            shares -= sold
        for o in todays:
            if o.side != "buy" or o.state == "rejected":
                continue
            if o.state in OPEN_STATES and o.report_status not in TERMINAL_STATUS:
                shares += o.shares
                cost += Decimal(o.price) * o.shares
            else:
                shares += o.filled
                cost += Decimal(o.filled_value)
    return shares, cost


def exposure(intents, orders):
    """(cost of live intents, {symbol: (shares, cost)} of ended ones) from one verified snapshot.

    Ended intents (cancelled, frozen, stopped) may still hold shares, but the owner sells those in
    the broker App, which the ledger never sees: see released()."""
    by_intent = defaultdict(list)
    for o in orders:
        by_intent[o.intent_id].append(o)
    live, ended = Decimal(0), {}
    for intent_id, rows in by_intent.items():
        shares, cost = _held(rows)
        if not shares:
            continue
        if intents[intent_id].state in LIVE:
            live += cost
        else:
            symbol = json.loads(intents[intent_id].payload)["symbol"]
            before = ended.get(symbol, (0, Decimal(0)))
            ended[symbol] = (before[0] + shares, before[1] + cost)
    return live, ended


def total(intents, orders):
    """The whole cost by the ledger alone (nothing released)."""
    live, ended = exposure(intents, orders)
    return live + sum((cost for _, cost in ended.values()), Decimal(0))


def released(ended, available):
    """Cost of ended intents whose shares are no longer in the account.

    available: symbol -> the account's shares not needed by live intents, or None when unknown
    (then nothing is released)."""
    out = Decimal(0)
    for symbol, (shares, cost) in ended.items():
        free = available(symbol)
        if free is not None and free < shares:
            out += cost * (shares - max(0, free)) / shares
    return out
