"""「釋放 編號」: the owner says an ended order holds nothing any more, so it stops using the holding cap.

An ended order (stopped, cancelled) keeps its cost in the cap: whether its shares were sold in the
broker's App, or whether an unclear buy ever filled, is something the ledger cannot know. The
broker's inventory cannot settle it either: an empty or cut-off reply looks just like "all sold".
So only the owner's own confirmation takes it out.

One document, one signed entry per order. The signature covers the intent's and its orders' row
MACs, which never change again once it ended and its days are past. A missing, changed or
unreadable entry simply counts the cost again: failing here can only stop buys, never allow one.
"""
import hashlib
import hmac

from app.trading import live_ledger as ledger
from app.trading.live_exposure import cost_of, shares_of

KEY = "trade:released"


def _mac(key, intent, orders):
    body = {"intent": intent.id, "owner": intent.owner, "row": intent.mac,
            "orders": sorted([o.request_id, o.mac] for o in orders)}
    return hmac.new(key.encode(), ("release" + ledger.canonical(body)).encode(), hashlib.sha256).hexdigest()


def _signed(record, key, intent, orders):
    entry = record.get(intent.id) if isinstance(record, dict) else None
    return (isinstance(entry, dict) and isinstance(key, str) and len(key) >= 32
            and ledger.same_mac(entry.get("mac"), _mac(key, intent, orders)))


def freed(record, key, intents, orders):
    """Ids of ended orders with a valid confirmation, from one verified snapshot."""
    if not isinstance(record, dict) or not record:
        return frozenset()
    return frozenset(i for i in record if i in intents and intents[i].state in ledger.FINAL_STATES
                     and _signed(record, key, intents[i], [o for o in orders if o.intent_id == i]))


def read_freed(key, intents, orders):
    from app.db import get
    try:
        return freed(get(KEY, None), key, intents, orders)
    except Exception:
        return frozenset()   # Unreadable: everything counts.


def leftovers(intents, orders, done, today):
    """Ended orders still using the cap: [(intent, shares, cost, may be released today)]. An order of
    today may still fill, so it cannot be released before tomorrow."""
    out = []
    for intent in sorted(intents.values(), key=lambda r: r.created_at):
        if intent.state not in ledger.FINAL_STATES or intent.id in done:
            continue
        mine = [o for o in orders if o.intent_id == intent.id]
        cost = cost_of(mine)
        if cost > 0:
            out.append((intent, shares_of(mine), cost, all(o.trade_date < today for o in mine)))
    return out


def confirm(key, intent, orders, at):
    """Store the owner's confirmation."""
    from app.db import update_locked
    entry = {"at": at, "mac": _mac(key, intent, orders)}

    def decide(last):
        return {KEY: {**(last if isinstance(last, dict) else {}), intent.id: entry}}, None
    update_locked(KEY, decide, timeout_seconds=10)
