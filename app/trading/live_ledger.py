"""Durable state for live LINE-card orders (Yuanta SPARK).

Three tables, all written with compare-and-swap on a version column:

* ``live_intents``  one row per armed card order: state machine
  armed -> active -> holding -> done, plus cancel_requested / cancelled /
  frozen / expired. ``cancelled`` and ``frozen`` are never left automatically.
* ``live_orders``   one row per broker order we tried to send. The unique key
  (intent_id, side, board, trade_date) means a restart can never allocate a
  second buy for the same leg, or a second sell for the same leg and day.
  A row is written as ``submitting`` BEFORE the SDK call; a row that is still
  ``submitting`` after a crash is treated as ``unknown`` and never resent.
* ``live_outbox``   LINE messages to the owner, with a unique event id so a
  retried step never sends the same notice twice.

Authorisation: Render signs each armed intent with ``TRADE_SIGNING_KEY``
(HMAC-SHA256); the executor verifies it, so a database writer without the key
cannot create an executable order. Every later write also stores a MAC over
the whole row (state, fills, order numbers), so a changed row is detected and
frozen instead of being trusted.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from decimal import Decimal

from sqlalchemy import Float, Integer, String, Text, UniqueConstraint, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, Session

POLICY = "live_v1"
LIVE_STATES = ("armed", "active", "holding", "cancel_requested")
FINAL_STATES = ("done", "cancelled", "frozen", "expired")
# Order states. 'submitting' is persisted before the SDK call.
OPEN_ORDER_STATES = ("submitting", "accepted", "unknown")


class LiveIntent(Base):
    __tablename__ = "live_intents"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner: Mapped[str] = mapped_column(String(64))
    policy: Mapped[str] = mapped_column(String(20))
    payload: Mapped[str] = mapped_column(Text)          # the normalised intent (JSON)
    signature: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[float] = mapped_column(Float)
    state: Mapped[str] = mapped_column(String(20), index=True)
    reason: Mapped[str] = mapped_column(String(60), default="")
    # Shares bought and their total cost (Decimal text), fixed after the buy day closes.
    bought: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[str] = mapped_column(String(30), default="0")
    sold: Mapped[int] = mapped_column(Integer, default=0)
    reconciled_through: Mapped[str] = mapped_column(String(10), default="")  # last session fully closed out
    # Every order row this intent ever reserved (JSON list of request ids), written in the same
    # transaction as the order. Covered by the row MAC, so a deleted order row is detected.
    orders: Mapped[str] = mapped_column(Text, default="[]")
    version: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[float] = mapped_column(Float, default=0.0)
    mac: Mapped[str] = mapped_column(String(64), default="")


class LiveOrder(Base):
    __tablename__ = "live_orders"
    request_id: Mapped[str] = mapped_column(String(20), primary_key=True)
    intent_id: Mapped[str] = mapped_column(String(40), index=True)
    side: Mapped[str] = mapped_column(String(4))        # buy / sell
    board: Mapped[str] = mapped_column(String(8))       # regular / odd
    trade_date: Mapped[str] = mapped_column(String(10), index=True)
    symbol: Mapped[str] = mapped_column(String(8))
    shares: Mapped[int] = mapped_column(Integer)
    price: Mapped[str] = mapped_column(String(12))
    state: Mapped[str] = mapped_column(String(16))      # submitting/accepted/rejected/unknown/closed
    order_no: Mapped[str] = mapped_column(String(10), default="")
    code: Mapped[str] = mapped_column(String(40), default="")   # fixed reason code, never broker text
    report_status: Mapped[int] = mapped_column(Integer, default=-1)
    filled: Mapped[int] = mapped_column(Integer, default=0)
    filled_value: Mapped[str] = mapped_column(String(30), default="0")
    cancel_state: Mapped[str] = mapped_column(String(16), default="")  # ''/requested/sent/rejected/unknown
    version: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[float] = mapped_column(Float, default=0.0)
    mac: Mapped[str] = mapped_column(String(64), default="")
    __table_args__ = (UniqueConstraint("intent_id", "side", "board", "trade_date"),)


class LiveManifest(Base):
    """One row: the MAC of every intent and order row as last written. Updated in the
    same transaction as each of those writes (row-locked), so putting back an older copy
    of a single row, or deleting one, no longer matches. (Rolling the whole database
    back together is outside what this can detect.)"""
    __tablename__ = "live_manifest"
    id: Mapped[str] = mapped_column(String(8), primary_key=True)
    body: Mapped[str] = mapped_column(Text, default='{"i":{},"o":{}}')
    version: Mapped[int] = mapped_column(Integer, default=0)
    mac: Mapped[str] = mapped_column(String(64), default="")


class LiveOutbox(Base):
    __tablename__ = "live_outbox"
    event_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    owner: Mapped[str] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(10), index=True)  # pending / sent / failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[float] = mapped_column(Float)


INTENT_FIELDS = ("id", "owner", "policy", "payload", "signature", "created_at", "state", "reason", "bought", "cost",
                 "sold", "reconciled_through", "orders", "version")
ORDER_FIELDS = ("request_id", "intent_id", "side", "board", "trade_date", "symbol", "shares", "price", "state",
                "order_no", "code", "report_status", "filled", "filled_value", "cancel_state", "version")
_key = None


def use_key(key):
    """Set the signing key for this process (the executor passes its own env)."""
    global _key
    _key = key


def current_key():
    key = _key if _key is not None else os.environ.get("TRADE_SIGNING_KEY", "")
    if not isinstance(key, str) or len(key) < 32:
        raise RuntimeError("signing key missing")
    return key


def _row_mac(kind, values, fields):
    data = {name: values[name] for name in fields}
    data["created_at"] = int(data["created_at"]) if "created_at" in data else None
    return hmac.new(current_key().encode(), (kind + canonical(data)).encode(), hashlib.sha256).hexdigest()


def _values(row, fields):
    return {name: getattr(row, name) for name in fields}


def intact(row):
    """True when the row is exactly as the last keyed writer left it."""
    fields = INTENT_FIELDS if isinstance(row, LiveIntent) else ORDER_FIELDS
    kind = "intent" if isinstance(row, LiveIntent) else "order"
    try:
        expected = _row_mac(kind, _values(row, fields), fields)
    except (RuntimeError, TypeError, ValueError):
        return False
    return same_mac(expected, row.mac or "")


def _manifest_mac(body, version):
    return hmac.new(current_key().encode(), ("manifest" + str(version) + canonical(body)).encode(),
                    hashlib.sha256).hexdigest()


def ensure_manifest():
    """Create the manifest row once (empty). A missing manifest with rows present fails verification."""
    with Session() as s:
        if s.get(LiveManifest, "main") is not None:
            return
    body = {"i": {}, "o": {}}
    try:
        with Session.begin() as s:
            s.add(LiveManifest(id="main", body=canonical(body), version=0, mac=_manifest_mac(body, 0)))
    except IntegrityError:
        pass


def _record(s, kind, key, mac, previous):
    """Inside a write transaction: put this row's new MAC in the manifest (row-locked).

    ``previous`` is the MAC of the row as the writer read it (None for a new row); it must
    be the manifest's current entry, so an older copy put back in between is never blessed."""
    manifest = s.scalars(select(LiveManifest).where(LiveManifest.id == "main").with_for_update()).first()
    if manifest is None:
        raise _Stale()
    body = json.loads(manifest.body)
    if not same_mac(_manifest_mac(body, manifest.version), manifest.mac or ""):
        raise _Stale()
    current = body[kind].get(key)
    if (previous is None) != (current is None) or (previous is not None and
                                                   not same_mac(previous, current)):
        raise _Stale()
    body[kind][key] = mac
    manifest.version += 1
    manifest.body = canonical(body)
    manifest.mac = _manifest_mac(body, manifest.version)


def snapshot():
    """(problem, intents by id, orders) from ONE read, checked against the manifest.

    The manifest is read first with a shared lock, so keyed writers (who lock it
    before committing) cannot interleave; anything else that changed, hid or put
    back a row shows up as a problem. problem is '' or a fixed code."""
    with Session.begin() as s:
        manifest = s.scalars(select(LiveManifest).where(LiveManifest.id == "main")
                             .with_for_update(read=True)).first()
        intent_rows = list(s.scalars(select(LiveIntent)))
        order_rows = list(s.scalars(select(LiveOrder)))
        s.expunge_all()
    intents = {r.id: r for r in intent_rows}
    if not all(intact(r) for r in intent_rows + order_rows):
        return "row_changed", intents, order_rows  # Every row's MAC is recomputed, not just compared.
    macs_i = {r.id: r.mac for r in intent_rows}
    macs_o = {r.request_id: r.mac for r in order_rows}
    if manifest is None:
        return ("manifest_missing" if macs_i or macs_o else ""), intents, order_rows
    try:
        body = json.loads(manifest.body)
        good = same_mac(_manifest_mac(body, manifest.version), manifest.mac or "")
    except (ValueError, TypeError, RuntimeError):
        good = False
    if not good:
        return "manifest_bad", intents, order_rows
    if body.get("i") != macs_i:
        return "manifest_intents", intents, order_rows
    if body.get("o") != macs_o:
        return "manifest_orders", intents, order_rows
    return "", intents, order_rows


def unkeyed_problem():
    """What can be checked WITHOUT the signing key: the manifest still lists exactly the rows and
    row MACs that are stored (a deleted, added or re-MACed row shows). A field edited while the old
    MAC is kept cannot be seen here; only the keyed snapshot() catches that. '' or a fixed code."""
    with Session.begin() as s:
        manifest = s.scalars(select(LiveManifest).where(LiveManifest.id == "main")
                             .with_for_update(read=True)).first()
        macs_i = {i: m for i, m in s.execute(select(LiveIntent.id, LiveIntent.mac))}
        macs_o = {i: m for i, m in s.execute(select(LiveOrder.request_id, LiveOrder.mac))}
    if manifest is None:
        return "manifest_missing" if macs_i or macs_o else ""
    try:
        body = json.loads(manifest.body)
    except (ValueError, TypeError):
        return "manifest_bad"
    if not isinstance(body, dict) or body.get("i") != macs_i or body.get("o") != macs_o:
        return "manifest_rows"
    return ""


def manifest_problem():
    """'' when every intent and order row is exactly as last written, else a fixed code."""
    return snapshot()[0]


def same_mac(a, b):
    """Constant-time compare; anything that is not a hex string simply does not match."""
    if not isinstance(a, str) or not isinstance(b, str) or not a.isascii() or not b.isascii():
        return False
    return hmac.compare_digest(a, b)


def canonical(fields):
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def signed_fields(intent_id, owner, intent, created_at):
    """What the signature covers. created_at is whole seconds so it survives a JSON round trip."""
    return {"id": intent_id, "owner": owner, "policy": POLICY, "env": "PROD",
            "intent": intent, "created_at": int(created_at)}


def sign(key, fields):
    if not isinstance(key, str) or len(key) < 32:
        raise ValueError("signing key too short")
    return hmac.new(key.encode(), canonical(fields).encode(), hashlib.sha256).hexdigest()


def verify(key, row):
    """True when the row's signature matches its stored contents."""
    try:
        intent = json.loads(row.payload)
        expected = sign(key, signed_fields(row.id, row.owner, intent, row.created_at))
    except (ValueError, TypeError):
        return False
    return row.policy == POLICY and same_mac(expected, row.signature or "")


class _Stale(Exception):
    pass


# Intents ------------------------------------------------------------------
class IntentsChanged(Exception):
    """create_intent(seen=...): the owner has another live order on this stock not seen before."""


def create_intent(key, intent_id, owner, intent, now=None, seen=None, day=""):
    """Store a signed, armed intent. Returns False when the id already exists.

    seen: id prefixes (8 characters) of the live orders on this stock the owner was shown (also a
    frozen one whose order of `day` may still be at the broker). Any other one raises IntentsChanged. Checked while holding the manifest row, which every keyed
    write locks, so two cards confirmed at the same moment cannot both pass."""
    created = int(time.time() if now is None else now)
    signature = sign(key, signed_fields(intent_id, owner, intent, created))
    values = dict(id=intent_id, owner=owner, policy=POLICY, payload=canonical(intent), signature=signature,
                  created_at=created, state="armed", reason="", bought=0, cost="0", sold=0, reconciled_through="",
                  orders="[]", version=0)
    ensure_manifest()
    mac = _row_mac("intent", values, INTENT_FIELDS)
    try:
        with Session.begin() as s:
            if seen is not None and s.get(LiveIntent, intent_id) is None:
                s.scalars(select(LiveManifest).where(LiveManifest.id == "main").with_for_update()).first()
                resting = select(LiveOrder.intent_id).where(LiveOrder.trade_date == day,
                                                            LiveOrder.state.in_(OPEN_ORDER_STATES))
                for other in s.scalars(select(LiveIntent).where(
                        LiveIntent.owner == owner, LiveIntent.state.in_(LIVE_STATES)
                        | ((LiveIntent.state == "frozen") & LiveIntent.id.in_(resting)))):
                    if json.loads(other.payload).get("symbol") == intent["symbol"] and other.id[:8] not in seen:
                        raise IntentsChanged()
            s.add(LiveIntent(**values, updated_at=time.time(), mac=mac))
            s.flush()
            _record(s, "i", intent_id, mac, None)
        return True
    except IntegrityError:
        return False
    except _Stale:
        raise RuntimeError("ledger manifest unusable") from None


def get_intent(intent_id):
    with Session() as s:
        return s.get(LiveIntent, intent_id)


def live_intents():
    """Every intent that may still need work, oldest first (no page limit)."""
    with Session() as s:
        return list(s.scalars(select(LiveIntent).where(LiveIntent.state.in_(LIVE_STATES))
                              .order_by(LiveIntent.created_at)))


def owner_intents(owner, limit=20):
    """Open intents first (all of them), then the most recent finished ones."""
    with Session() as s:
        live = list(s.scalars(select(LiveIntent).where(LiveIntent.owner == owner, LiveIntent.state.in_(LIVE_STATES))
                              .order_by(LiveIntent.created_at.desc())))
        done = list(s.scalars(select(LiveIntent).where(LiveIntent.owner == owner, LiveIntent.state.not_in(LIVE_STATES))
                              .order_by(LiveIntent.created_at.desc()).limit(limit)))
    return live + done


def find_owner_intents(owner, prefix):
    """Every intent of this owner whose id starts with prefix (hex only), regardless of age."""
    if not prefix or any(ch not in "0123456789abcdef" for ch in prefix):
        return []
    with Session() as s:
        return list(s.scalars(select(LiveIntent).where(LiveIntent.owner == owner,
                                                       LiveIntent.id.startswith(prefix, autoescape=True))))


def move_intent(row, notice=None, **values):
    """Compare-and-swap update; False when someone else changed the row first.

    A cancelled or frozen intent never moves again, except frozen -> frozen.
    notice=(event id, text): the owner's LINE message, queued in the same transaction, so a
    program that dies here can never leave an order stopped without the owner being told.
    """
    if row.state in FINAL_STATES or not intact(row):
        return False  # Never write from a row that is not exactly as last written.
    values = dict(values, version=row.version + 1)
    merged = {**_values(row, INTENT_FIELDS), **values}
    values.update(updated_at=time.time(), mac=_row_mac("intent", merged, INTENT_FIELDS))
    try:
        with Session.begin() as s:
            changed = s.execute(update(LiveIntent).where(
                LiveIntent.id == row.id, LiveIntent.version == row.version,
                LiveIntent.state.not_in(FINAL_STATES)).values(**values)).rowcount
            if changed:
                _record(s, "i", row.id, values["mac"], row.mac)
                _queue(s, notice, row.owner)
    except _Stale:
        return False
    if changed:
        for name, value in values.items():
            setattr(row, name, value)
    return bool(changed)


def request_cancel(intent_id, owner):
    """Owner's LINE cancel. Returns the new state, or None when not found/not theirs."""
    for _ in range(5):
        row = get_intent(intent_id)
        if row is None or row.owner != owner:
            return None
        if not intact(row):
            return "tampered"
        if row.state in FINAL_STATES:
            return row.state
        target = "cancelled" if row.state == "armed" else "cancel_requested"
        if row.state == "cancel_requested" or move_intent(row, state=target, reason="owner_cancel"):
            return row.state
    return None


# Orders -------------------------------------------------------------------
def orders_for(intent_id):
    with Session() as s:
        return list(s.scalars(select(LiveOrder).where(LiveOrder.intent_id == intent_id)
                              .order_by(LiveOrder.trade_date, LiveOrder.side, LiveOrder.board)))


def orders_on(trade_date):
    with Session() as s:
        return list(s.scalars(select(LiveOrder).where(LiveOrder.trade_date == trade_date)))


def order_ids(row):
    try:
        ids = json.loads(row.orders or "[]")
    except ValueError:
        return None
    return ids if isinstance(ids, list) and all(isinstance(i, str) for i in ids) else None


def reserve_order(row, request_id, side, board, trade_date, symbol, shares, price, *, states, fence=None):
    """Persist the order as 'submitting' before it is sent, in ONE transaction that also

    * moves the intent row by compare-and-swap (its version, an allowed state, the
      new request id appended to its order list, a fresh MAC), and
    * when ``fence=(key, owner, seconds)``, extends the executor lease, so an
      executor whose lease lapsed can never reserve.

    Returns "ok", "exists" (this leg/day already has an order) or "stale" (the
    intent or lease changed: send nothing)."""
    from app.db import Lease
    ids = order_ids(row)
    if ids is None or row.state not in states or row.state in FINAL_STATES or not intact(row):
        return "stale"
    values = dict(request_id=request_id, intent_id=row.id, side=side, board=board, trade_date=trade_date,
                  symbol=symbol, shares=int(shares), price=f"{Decimal(price):.2f}", state="submitting", order_no="",
                  code="", report_status=-1, filled=0, filled_value="0", cancel_state="", version=0)
    moved = dict(orders=canonical(ids + [request_id]), version=row.version + 1)
    merged = {**_values(row, INTENT_FIELDS), **moved}
    moved.update(updated_at=time.time(), mac=_row_mac("intent", merged, INTENT_FIELDS))
    order_mac = _row_mac("order", values, ORDER_FIELDS)
    try:
        with Session.begin() as s:
            if fence is not None:
                key, owner, seconds = fence
                now = time.time()
                if not s.execute(update(Lease).where(Lease.key == key, Lease.owner == owner, Lease.expires_at > now)
                                 .values(expires_at=now + seconds)).rowcount:
                    raise _Stale()
            if not s.execute(update(LiveIntent).where(
                    LiveIntent.id == row.id, LiveIntent.version == row.version,
                    LiveIntent.state.in_(states)).values(**moved)).rowcount:
                raise _Stale()
            s.add(LiveOrder(**values, updated_at=time.time(), mac=order_mac))
            s.flush()  # The unique leg/day key fails here, before the manifest changes.
            _record(s, "i", row.id, moved["mac"], row.mac)
            _record(s, "o", request_id, order_mac, None)
    except _Stale:
        return "stale"
    except IntegrityError:
        return "exists"
    for name, value in moved.items():
        setattr(row, name, value)
    return "ok"


def move_order(row, notice=None, **values):
    """Compare-and-swap update of one order. notice=(event id, owner, text): as in move_intent."""
    if not intact(row):
        return False  # Never write from a row that is not exactly as last written.
    values = dict(values, version=row.version + 1)
    merged = {**_values(row, ORDER_FIELDS), **values}
    values.update(updated_at=time.time(), mac=_row_mac("order", merged, ORDER_FIELDS))
    try:
        with Session.begin() as s:
            changed = s.execute(update(LiveOrder).where(LiveOrder.request_id == row.request_id,
                                                        LiveOrder.version == row.version).values(**values)).rowcount
            if changed:
                _record(s, "o", row.request_id, values["mac"], row.mac)
                if notice:
                    _queue(s, (notice[0], notice[2]), notice[1])
    except _Stale:
        return False
    if changed:
        for name, value in values.items():
            setattr(row, name, value)
    return bool(changed)


# Outbox -------------------------------------------------------------------
def _queue(s, notice, owner):
    """Queue (event id, text) inside the caller's transaction, once per event id. The caller holds
    the manifest row, which every keyed write locks, so two such writes cannot race on one id;
    against notify() the savepoint keeps the state change when the id was just taken."""
    if not notice or s.get(LiveOutbox, notice[0][:80]) is not None:
        return
    try:
        with s.begin_nested():
            s.add(LiveOutbox(event_id=notice[0][:80], owner=owner, text=notice[1], state="pending",
                             attempts=0, created_at=time.time()))
    except IntegrityError:
        pass


def notify(event_id, owner, text):
    """Queue one LINE message; the same event id is queued once."""
    try:
        with Session.begin() as s:
            s.add(LiveOutbox(event_id=event_id[:80], owner=owner, text=text, state="pending",
                             attempts=0, created_at=time.time()))
        return True
    except IntegrityError:
        return False


def pending_notices(limit=20):
    with Session() as s:
        return list(s.scalars(select(LiveOutbox).where(LiveOutbox.state == "pending")
                              .order_by(LiveOutbox.created_at).limit(limit)))


def undelivered_notices(owner, older_than=300, now=None):
    """How many LINE notices never reached the owner: given up, or still waiting after a while.
    LINE replies are free and separate from pushes, so 「查單」 can say it when pushes fail."""
    now = time.time() if now is None else now
    with Session() as s:
        rows = s.execute(select(LiveOutbox.state, LiveOutbox.created_at).where(
            LiveOutbox.owner == owner, LiveOutbox.state.in_(("pending", "failed")),
            LiveOutbox.created_at > now - 7 * 86400)).all()
    return sum(1 for state, created in rows if state == "failed" or created < now - older_than)


def mark_notice(event_id, sent, max_attempts=20):
    with Session.begin() as s:
        row = s.get(LiveOutbox, event_id)
        if row is None or row.state != "pending":
            return
        row.attempts += 1
        if sent:
            row.state = "sent"
        elif row.attempts >= max_attempts:
            row.state = "failed"
