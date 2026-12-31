import json
import time
from datetime import datetime, timezone
from sqlalchemy import create_engine, String, Text, Boolean, UniqueConstraint, Float
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from app.config import settings
url=settings.database_url.replace('postgres://','postgresql+psycopg://',1)
if url.startswith('postgresql://'): url=url.replace('postgresql://','postgresql+psycopg://',1)
if __import__('os').environ.get('PRODUCTION_DB_REQUIRED') == 'true' and not url.startswith('postgresql'):
    # Set by every workflow that reads the production DATABASE_URL. Outside main that secret is
    # withheld; stop here instead of silently using SQLite,
    # which would make a branch run look like a passing check (fixed text only: public logs).
    raise RuntimeError('production database not provided to this run (production database is main only)')
if url.startswith('sqlite'):
    # hide_parameters keeps bound values (user ids, message text) out of tracebacks in public CI logs.
    engine = create_engine(url, pool_pre_ping=True, hide_parameters=True, connect_args={'check_same_thread': False})
else:
    engine = create_engine(
        url,
        pool_pre_ping=True,
        hide_parameters=True,
        pool_size=3,
        max_overflow=2,
        pool_timeout=5,
        pool_recycle=300,
        pool_use_lifo=True,
        connect_args={'connect_timeout': 5},
    )
Session=sessionmaker(engine,expire_on_commit=False)
# Plain reads need no transaction: without one a read is pre-ping + SELECT (2 round trips)
# instead of pre-ping + BEGIN + SELECT + ROLLBACK (4). Same pool; the isolation level is a
# client-side flag set on checkout and reset on return. Never use it to write, and never for a
# read bounded by timeout_seconds (SET LOCAL needs a transaction).
def read_sessionmaker(bind):
    return sessionmaker(bind.execution_options(isolation_level='AUTOCOMMIT'),expire_on_commit=False)
ReadSession=read_sessionmaker(engine)
class Base(DeclarativeBase): pass
class Watch(Base):
    __tablename__='watchlist'
    id:Mapped[int]=mapped_column(primary_key=True)
    user:Mapped[str]=mapped_column(String(100))
    symbol:Mapped[str]=mapped_column(String(30))
    __table_args__=(UniqueConstraint('user','symbol'),)
class Preference(Base):
    __tablename__='preferences'
    user:Mapped[str]=mapped_column(String(100),primary_key=True)
    enabled:Mapped[bool]=mapped_column(Boolean,default=False)
class Document(Base):
    __tablename__='documents'
    key:Mapped[str]=mapped_column(String(240),primary_key=True)
    payload:Mapped[str]=mapped_column(Text)
class Lease(Base):
    __tablename__='worker_leases'
    key:Mapped[str]=mapped_column(String(240),primary_key=True)
    owner:Mapped[str]=mapped_column(String(64))
    expires_at:Mapped[float]=mapped_column(Float,index=True)
class ProviderBudget(Base):
    __tablename__='provider_budgets'
    key:Mapped[str]=mapped_column(String(100),primary_key=True)
    used:Mapped[int]=mapped_column(default=0)
    expires_at:Mapped[float]=mapped_column(Float,index=True)
def init_db():
    from app.trading import models, fees, live_ledger  # register paper and live-order tables before metadata creation
    from app.day_trader import access_models, ai_usage  # register V2.5 tables
    from app.api import device_sessions  # register device session table
    from app.services import disclosures  # register disclosure event/delivery tables
    Base.metadata.create_all(engine)
def put(key,value):
    put_many({key: value})


class DeadlineExceeded(Exception):
    """A bounded read or write ran out of time before it could start a statement."""


def _limit_statements(session, deadline):
    """Bound the next statement and lock wait to what is left before ``deadline``.

    ``deadline`` is an absolute time.monotonic() value taken when the call
    started, so connection checkout and pre-ping count against it; call again
    before each statement (and before COMMIT) to keep the whole transaction
    inside it. SET LOCAL ends with the transaction: pooled connections keep no
    limit. On SQLite this only checks the deadline."""
    if deadline is None:
        return
    import time
    # Session checks a connection out lazily (with pre-ping) on first use:
    # force it here so that wait is measured before any SQL is sent.
    session.connection()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DeadlineExceeded('database deadline passed')
    if engine.dialect.name == 'postgresql':
        from sqlalchemy import text
        ms = max(1, int(remaining * 1000))
        session.execute(text('SET LOCAL statement_timeout = %d' % ms))
        session.execute(text('SET LOCAL lock_timeout = %d' % ms))


def _deadline(timeout_seconds):
    import time
    return None if timeout_seconds is None else time.monotonic() + timeout_seconds


def is_query_timeout(exc):
    """True for a deadline passed before a statement, or a PostgreSQL
    statement/lock timeout cancellation."""
    if isinstance(exc, DeadlineExceeded):
        return True
    orig = getattr(exc, 'orig', None)
    return type(orig).__name__ in ('QueryCanceled', 'LockNotAvailable')


def put_many(documents, timeout_seconds=None):
    """Publish related documents atomically, using one upsert per bounded batch.

    With timeout_seconds, connection checkout, every upsert and the start of
    COMMIT must fall inside that many seconds; otherwise the transaction is
    rolled back. PostgreSQL 16 disables statement_timeout before the commit
    itself, so a slow commit is not bounded and its outcome can be unknown to
    the caller; all documents still commit or roll back together."""
    if not documents:
        return
    _forget(documents)
    deadline = _deadline(timeout_seconds)
    if engine.dialect.name == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    rows = [
        {'key': key, 'payload': json.dumps(value, ensure_ascii=False, allow_nan=False)}
        for key, value in sorted(documents.items())
    ]
    with Session.begin() as session:
        for start in range(0, len(rows), 80):
            _limit_statements(session, deadline)
            statement = insert(Document).values(rows[start:start + 80])
            session.execute(statement.on_conflict_do_update(
                index_elements=[Document.key],
                set_={'payload': statement.excluded.payload},
            ))
        # Refuse to start COMMIT past the deadline. The commit itself is not
        # bounded on PostgreSQL 16 (statement_timeout is off by then).
        _limit_statements(session, deadline)

from contextvars import ContextVar
from contextlib import contextmanager
_shared_reads = ContextVar('shared_document_reads', default=None)


@contextmanager
def shared_reads(keys):
    """Within one job run, read whole-market documents from the database once.

    Only the exact ``keys`` given are kept, as the stored JSON
    text: every read still decodes a fresh object, so callers that change what
    they read cannot affect each other. A missing key is read again every time.
    Any write through this module drops the written keys. Yields counters for
    the job log.

    A reader sees each listed document as it was when first read in the run
    (at most the job's own budget, about two minutes, old), so it may combine
    it with fresher per-symbol documents. That is acceptable for these slowly
    changing market-wide documents; code that would act on a missing or
    expired copy must call forget_shared() and read again."""
    if _shared_reads.get() is not None:
        yield _shared_reads.get()['stats']
        return
    state = {'keys': frozenset(keys), 'payloads': {},
             'stats': {'hits': 0, 'fetched': 0, 'fetched_bytes': 0, 'db_read_calls': 0, 'db_read_ms': 0}}
    token = _shared_reads.set(state)
    try:
        yield state['stats']
    finally:
        _shared_reads.reset(token)


def market_wide_keys():
    """Whole-market documents that per-symbol quote and rating code re-reads."""
    from app.providers.corporate_actions import CATALOG_FEEDS, catalog_key
    markets = ('TW', 'TWO')
    return ([prefix + market for prefix in ('fundamentals:index:', 'official:snapshot:', 'official:catalog:')
             for market in markets] + [catalog_key(feed) for feed in CATALOG_FEEDS]
            + ['etf:expense:TW'])


def _shared_state(key):
    state = _shared_reads.get()
    return state if state is not None and key in state['keys'] else None


def _remember(state, key, payload):
    # A missing document is not remembered: another job may create it during
    # this run, and readers treat "missing" as a reason to wait or download.
    if payload is None:
        return
    state['payloads'][key] = payload
    state['stats']['fetched'] += 1
    state['stats']['fetched_bytes'] += len(payload.encode())


def forget_shared(keys):
    """Drop shared copies so the next read sees the database's current value.

    Call before deciding from a missing or expired shared document: another
    job may have written a fresh one since this run first read it. Returns
    True when a shared copy was dropped."""
    state = _shared_reads.get()
    if state is None:
        return False
    dropped = [key for key in keys if key in state['payloads']]
    _forget(dropped)
    return bool(dropped)


def _forget(keys):
    state = _shared_reads.get()
    if state is not None:
        for key in keys:
            state['payloads'].pop(key, None)


def _timed_read(started):
    """Inside shared_reads(): count every database read and its wall time (job logs)."""
    state = _shared_reads.get()
    if state is not None:
        stats = state['stats']
        stats['db_read_calls'] += 1
        state['db_seconds'] = state.get('db_seconds', 0.0) + time.monotonic() - started
        stats['db_read_ms'] = int(state['db_seconds'] * 1000)


def get(key,default=None):
    state=_shared_state(key)
    if state is not None and key in state['payloads']:
        state['stats']['hits']+=1
        return json.loads(state['payloads'][key])
    started=time.monotonic()
    with ReadSession() as s:
        row=s.get(Document,key)
        payload=row.payload if row else None
    _timed_read(started)
    if state is not None:_remember(state,key,payload)
    return json.loads(payload) if payload is not None else default
def claim(key,value,timeout_seconds=None):
    from sqlalchemy.exc import IntegrityError
    _forget([key])
    try:
        deadline = _deadline(timeout_seconds)
        with Session.begin() as s:
            _limit_statements(s, deadline)
            s.add(Document(key=key,payload=json.dumps(value)))
        return True
    except IntegrityError: return False

def get_many(keys, timeout_seconds=None):
    """Read up to 80 documents; timeout_seconds bounds checkout plus the query."""
    from sqlalchemy import select
    keys=list(dict.fromkeys(keys))
    if len(keys)>80:raise ValueError('最多80個快取鍵')
    if not keys:
        return {}
    deadline = _deadline(timeout_seconds)
    states = {key: _shared_state(key) for key in keys}
    out = {}
    for key, state in states.items():
        if state is not None and key in state['payloads']:
            state['stats']['hits'] += 1
            out[key] = json.loads(state['payloads'][key])
    wanted = [key for key, state in states.items() if state is None or key not in state['payloads']]
    if not wanted:
        return out
    started = time.monotonic()
    with (Session() if deadline is not None else ReadSession()) as s:
        _limit_statements(s, deadline)
        payloads = {r.key: r.payload for r in s.scalars(select(Document).where(Document.key.in_(wanted)))}
    _timed_read(started)
    for key in wanted:
        if states[key] is not None:
            _remember(states[key], key, payloads.get(key))
        if key in payloads:
            out[key] = json.loads(payloads[key])
    return out


def documents_with_prefix(prefix, limit=100):
    from sqlalchemy import select
    with ReadSession() as s:
        return {r.key:json.loads(r.payload) for r in s.scalars(
            select(Document).where(Document.key.startswith(prefix, autoescape=True)).order_by(Document.key).limit(limit))}


def document_keys_with_prefix(prefix, limit=100):
    """Keys only, in the same order and limit as documents_with_prefix()."""
    from sqlalchemy import select
    with ReadSession() as s:
        return list(s.scalars(
            select(Document.key).where(Document.key.startswith(prefix, autoescape=True)).order_by(Document.key).limit(limit)))


def acquire_lease(key, seconds=180):
    """Atomic across processes and hosts, with bounded crash recovery."""
    import time,secrets
    from sqlalchemy import update
    from sqlalchemy.exc import IntegrityError
    now=time.time();owner=secrets.token_hex(16)
    with Session.begin() as s:
        changed=s.execute(update(Lease).where(Lease.key==key,Lease.expires_at<=now)
                          .values(owner=owner,expires_at=now+seconds)).rowcount
    if changed:return owner
    try:
        with Session.begin() as s:s.add(Lease(key=key,owner=owner,expires_at=now+seconds))
        return owner
    except IntegrityError:return None


def release_lease(key, owner):
    from sqlalchemy import delete
    with Session.begin() as s:s.execute(delete(Lease).where(Lease.key==key,Lease.owner==owner))


def renew_lease(key, owner, seconds=180):
    """Extend a lease only while ``owner`` still holds it; False if it lapsed."""
    import time
    from sqlalchemy import update
    now=time.time()
    with Session.begin() as s:
        return bool(s.execute(update(Lease).where(Lease.key==key,Lease.owner==owner,Lease.expires_at>now)
                              .values(expires_at=now+seconds)).rowcount)


def put_many_leased(documents, key, owner, seconds=180):
    """Upsert documents only while ``owner`` holds lease ``key``, in one transaction.

    The lease row is locked and extended in the same transaction as the
    write, so a writer whose lease lapsed can never commit stale documents."""
    import time
    from sqlalchemy import select, update
    if engine.dialect.name == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    _forget(documents)
    with Session.begin() as session:
        if engine.dialect.name=='postgresql':
            # Take the row lock first and only then read the clock: a writer
            # that waited for the lock past its expiry must see it expired.
            lease=session.execute(select(Lease.owner,Lease.expires_at).where(Lease.key==key)
                                  .with_for_update()).first()
            now=time.time()
            if lease is None or lease.owner!=owner or not lease.expires_at>now:
                return False
            session.execute(update(Lease).where(Lease.key==key).values(expires_at=now+seconds))
        else:
            # SQLite serialises writers. A no-op write takes the database
            # write lock first (waiting if needed); only then read the clock.
            session.execute(update(Lease).where(Lease.key==key).values(owner=Lease.owner))
            now=time.time()
            if not session.execute(update(Lease).where(Lease.key==key,Lease.owner==owner,Lease.expires_at>now)
                                   .values(expires_at=now+seconds)).rowcount:
                return False
        rows=[{'key':k,'payload':json.dumps(v,ensure_ascii=False,allow_nan=False)} for k,v in sorted(documents.items())]
        for start in range(0,len(rows),80):
            statement=insert(Document).values(rows[start:start+80])
            session.execute(statement.on_conflict_do_update(index_elements=[Document.key],
                                                            set_={'payload':statement.excluded.payload}))
    return True


def update_locked(lock_key, decide, timeout_seconds=None):
    """Read-decide-write in ONE transaction, serialised on document ``lock_key``.

    The row is created if missing (as JSON null) and locked (PostgreSQL FOR UPDATE; SQLite
    takes its database write lock first). ``decide(current)`` gets the locked document's value
    and returns (documents_to_write or None, result); the documents are written in the same
    transaction and ``result`` is returned. A second caller waits for the first to commit
    and then sees its write, so no waiting loop or lease is needed."""
    from sqlalchemy import select, update
    if engine.dialect.name == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    deadline = _deadline(timeout_seconds)
    with Session.begin() as session:
        _limit_statements(session, deadline)
        if engine.dialect.name == 'postgresql':
            session.execute(insert(Document).values(key=lock_key, payload='null')
                            .on_conflict_do_nothing(index_elements=[Document.key]))
            payload = session.execute(select(Document.payload).where(Document.key == lock_key)
                                      .with_for_update()).scalar_one()
        else:
            session.execute(update(Document).where(Document.key == lock_key).values(payload=Document.payload))
            session.execute(insert(Document).values(key=lock_key, payload='null')
                            .on_conflict_do_nothing(index_elements=[Document.key]))
            payload = session.execute(select(Document.payload).where(Document.key == lock_key)).scalar_one()
        documents, result = decide(json.loads(payload))
        if documents:
            _forget(documents)
            _limit_statements(session, deadline)
            rows = [{'key': k, 'payload': json.dumps(v, ensure_ascii=False, allow_nan=False)}
                    for k, v in sorted(documents.items())]
            statement = insert(Document).values(rows)
            session.execute(statement.on_conflict_do_update(index_elements=[Document.key],
                                                            set_={'payload': statement.excluded.payload}))
    return result


def budget_used(key):
    """Read-only: how much of a reserve_budget() key is used (0 when absent)."""
    from sqlalchemy import select
    with ReadSession() as s:
        used=s.execute(select(ProviderBudget.used).where(ProviderBudget.key==key)).scalar()
    return int(used or 0)


def reserve_budget(key, cap):
    """Two statements, independent of the size of the daily quota."""
    import time
    from sqlalchemy import update
    if engine.dialect.name=='postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    with Session.begin() as s:
        s.execute(insert(ProviderBudget).values(key=key,used=0,expires_at=time.time()+3*86400)
                  .on_conflict_do_nothing(index_elements=['key']))
        return bool(s.execute(update(ProviderBudget).where(ProviderBudget.key==key,ProviderBudget.used<cap)
                    .values(used=ProviderBudget.used+1)).rowcount)


@contextmanager
def owned_lease(key,seconds=180):
    """Like leased(), but yields the owner token (or None) for renew_lease()."""
    owner=acquire_lease(key,seconds)
    try:yield owner
    finally:
        if owner:release_lease(key,owner)


@contextmanager
def leased(key,seconds=180):
    """owned_lease() for callers that only need to know whether they got it."""
    with owned_lease(key,seconds) as owner:yield bool(owner)
