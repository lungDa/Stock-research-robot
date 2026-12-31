"""Total cost the system has at risk, for the owner's holding cap (owner, 2026-12-31).

The realized-loss breakers cannot see a falling holding: sells are only ever placed above the
buy price, so a crash realizes nothing. This cap bounds what can build up instead: a new buy
goes out only while (cost of shares still held) + (buys that may still fill) + (this buy) stays
at or below MAX_HOLDING_COST. Sells, cancels and settlement never pass through here.

Cost is price x shares without fees, the same figure as the card's amount and the order limits.
Pure functions over ledger rows; no I/O.
"""
from collections import defaultdict
from decimal import Decimal

MAX_HOLDING_COST = Decimal("100000")
REBUY_HELD = "rebuy_held"   # LiveIntent.reason: more was bought than the ledger knows.
OPEN_STATES = ("submitting", "accepted", "unknown")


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


def total(intents, orders, freed=frozenset()):
    """The whole cost by the ledger. freed: ended orders the owner confirmed are not held any more
    (live_release.freed), the only thing that ever takes an ended order's cost out."""
    by_intent = defaultdict(list)
    for o in orders:
        if o.intent_id not in freed:
            by_intent[o.intent_id].append(o)
    return sum((cost_of(rows) + (missed(rows) if intents[key].reason == REBUY_HELD else 0)
                for key, rows in by_intent.items()), Decimal(0))


def missed(rows):
    """Buys the broker filled without reporting it in time (live_rebuy_check): how many is not
    certain, so everything unfilled on the intent's last buy day counts until the owner cancels it."""
    last = max((o.trade_date for o in rows if o.side == "buy"), default="")
    return sum((Decimal(o.price) * (o.shares - o.filled) for o in rows
                if o.side == "buy" and o.trade_date == last and o.state == "closed"), Decimal(0))


def cost_of(rows):
    """One order's cost at risk: shares still held plus buys that may have filled."""
    _, cost, pending = _held(rows)
    return cost + sum((Decimal(o.price) * o.shares for o in pending), Decimal(0))


def shares_of(rows):
    shares, _, pending = _held(rows)
    return shares + sum(o.shares for o in pending)
