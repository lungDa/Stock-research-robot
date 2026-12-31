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

MAX_HOLDING_COST = Decimal("100000")
OPEN_STATES = ("submitting", "accepted", "unknown")
LIVE = ("armed", "active", "holding", "cancel_requested")


def _held(orders):
    """(settled shares, their cost, cost of buys not settled) of one intent.

    Settled sells release cost pro rata (sells of a day come before its buys: only shares of
    earlier sessions are sold). A buy not settled counts in full, even when the broker already
    calls it cancelled: its fills are certain only once the day is settled. A sell not settled
    releases nothing."""
    shares, cost, pending = 0, Decimal(0), []
    for day in sorted({o.trade_date for o in orders}):
        todays = [o for o in orders if o.trade_date == day]
        sold = min(shares, sum(o.filled for o in todays if o.side == "sell" and o.state == "closed"))
        if sold:
            cost -= cost * sold / shares
            shares -= sold
        for o in todays:
            if o.side != "buy" or o.state == "rejected":
                continue
            if o.state in OPEN_STATES:
                pending.append(o)
            else:
                shares += o.filled
                cost += Decimal(o.filled_value)
    return shares, cost, pending


def exposure(intents, orders, today):
    """(fixed cost, {symbol: [(shares, cost)] of ended intents}, {symbol: shares live intents hold}).

    Ended intents (cancelled, frozen, stopped) may still hold shares, but the owner sells those in
    the broker App, which the ledger never sees: only that part may be released by the inventory.
    A buy of today never is: until tomorrow its shares would not show there. An ended intent's buy
    of an earlier day (a day order, long gone) either shows in the inventory or never filled."""
    by_intent = defaultdict(list)
    for o in orders:
        by_intent[o.intent_id].append(o)
    fixed, ended, live_shares = Decimal(0), defaultdict(list), defaultdict(int)
    for intent_id, rows in by_intent.items():
        shares, cost, pending = _held(rows)
        symbol = json.loads(intents[intent_id].payload)["symbol"]
        live = intents[intent_id].state in LIVE
        for o in pending:
            value = Decimal(o.price) * o.shares
            if live or o.trade_date >= today:
                fixed += value
            else:
                ended[symbol].append((o.shares, value))
        if live:
            fixed += cost
            live_shares[symbol] += shares
        elif shares:
            ended[symbol].append((shares, cost))
    return fixed, dict(ended), dict(live_shares)


def total(intents, orders, today):
    """The whole cost by the ledger alone (nothing released)."""
    fixed, ended, _ = exposure(intents, orders, today)
    return fixed + sum((cost for lots in ended.values() for _, cost in lots), Decimal(0))


def released(ended, available):
    """Cost of ended intents whose shares are no longer in the account.

    available: symbol -> the account's shares not belonging to live intents, or None when unknown
    (then nothing is released). Which lot was sold is not known, so the dearest ones are kept."""
    out = Decimal(0)
    for symbol, lots in ended.items():
        free = available(symbol)
        if free is None:
            continue
        for shares, cost in sorted(lots, key=lambda lot: lot[1] / lot[0], reverse=True):
            kept = min(shares, max(0, free))
            free -= kept
            out += cost * (shares - kept) / shares
    return out
