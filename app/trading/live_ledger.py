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
cannot create an executable order.
"""
from __future__ import annotations

import hashlib
import hmac
import json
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
    version: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[float] = mapped_column(Float, default=0.0)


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
    __table_args__ = (UniqueConstraint("intent_id", "side", "board", "trade_date"),)


class LiveOutbox(Base):
    __tablename__ = "live_outbox"
    event_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    owner: Mapped[str] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(10), index=True)  # pending / sent / failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[float] = mapped_column(Float)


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
    return row.policy == POLICY and hmac.compare_digest(expected, row.signature or "")


# Intents ------------------------------------------------------------------
def create_intent(key, intent_id, owner, intent, now=None):
    """Store a signed, armed intent. Returns False when the id already exists."""
    created = int(time.time() if now is None else now)
    signature = sign(key, signed_fields(intent_id, owner, intent, created))
    try:
        with Session.begin() as s:
            s.add(LiveIntent(id=intent_id, owner=owner, policy=POLICY, payload=canonical(intent),
                             signature=signature, created_at=created, state="armed", version=0,
                             updated_at=time.time()))
        return True
    except IntegrityError:
        return False


def get_intent(intent_id):
    with Session() as s:
        return s.get(LiveIntent, intent_id)


def live_intents():
    """Every intent that may still need work, oldest first (no page limit)."""
    with Session() as s:
        return list(s.scalars(select(LiveIntent).where(LiveIntent.state.in_(LIVE_STATES))
                              .order_by(LiveIntent.created_at)))


def owner_intents(owner, limit=20):
    with Session() as s:
        return list(s.scalars(select(LiveIntent).where(LiveIntent.owner == owner)
                              .order_by(LiveIntent.created_at.desc()).limit(limit)))


def move_intent(row, **values):
    """Compare-and-swap update; False when someone else changed the row first.

    A cancelled or frozen intent never moves again, except frozen -> frozen.
    """
    values = dict(values, version=row.version + 1, updated_at=time.time())
    with Session.begin() as s:
        changed = s.execute(update(LiveIntent).where(
            LiveIntent.id == row.id, LiveIntent.version == row.version,
            LiveIntent.state.not_in(("cancelled", "frozen", "done", "expired"))).values(**values)).rowcount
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


def reserve_order(request_id, intent_id, side, board, trade_date, symbol, shares, price):
    """Persist the order as 'submitting' before it is sent. False if this leg/day already has one."""
    try:
        with Session.begin() as s:
            s.add(LiveOrder(request_id=request_id, intent_id=intent_id, side=side, board=board,
                            trade_date=trade_date, symbol=symbol, shares=int(shares), price=f"{Decimal(price):.2f}",
                            state="submitting", version=0, updated_at=time.time()))
        return True
    except IntegrityError:
        return False


def move_order(row, **values):
    values = dict(values, version=row.version + 1, updated_at=time.time())
    with Session.begin() as s:
        changed = s.execute(update(LiveOrder).where(LiveOrder.request_id == row.request_id,
                                                    LiveOrder.version == row.version).values(**values)).rowcount
    if changed:
        for name, value in values.items():
            setattr(row, name, value)
    return bool(changed)


# Outbox -------------------------------------------------------------------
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


def mark_notice(event_id, sent, max_attempts=5):
    with Session.begin() as s:
        row = s.get(LiveOutbox, event_id)
        if row is None or row.state != "pending":
            return
        row.attempts += 1
        if sent:
            row.state = "sent"
        elif row.attempts >= max_attempts:
            row.state = "failed"
