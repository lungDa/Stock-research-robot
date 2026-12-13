import json
from datetime import datetime, timezone
from sqlalchemy import create_engine, String, Text, Boolean, UniqueConstraint, Float
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from app.config import settings
url=settings.database_url.replace('postgres://','postgresql+psycopg://',1)
if url.startswith('postgresql://'): url=url.replace('postgresql://','postgresql+psycopg://',1)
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
    from app.trading import models, fees  # register paper tables before metadata creation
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

def get(key,default=None):
    with Session() as s:
        row=s.get(Document,key)
        return json.loads(row.payload) if row else default
def claim(key,value):
    from sqlalchemy.exc import IntegrityError
    try:
        with Session.begin() as s: s.add(Document(key=key,payload=json.dumps(value)))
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
    with Session() as s:
        _limit_statements(s, deadline)
        return {r.key:json.loads(r.payload) for r in s.scalars(select(Document).where(Document.key.in_(keys)))}


def documents_with_prefix(prefix, limit=100):
    from sqlalchemy import select
    with Session() as s:
        return {r.key:json.loads(r.payload) for r in s.scalars(
            select(Document).where(Document.key.startswith(prefix, autoescape=True)).order_by(Document.key).limit(limit))}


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


from contextlib import contextmanager
@contextmanager
def owned_lease(key,seconds=180):
    """Like leased(), but yields the owner token (or None) for renew_lease()."""
    owner=acquire_lease(key,seconds)
    try:yield owner
    finally:
        if owner:release_lease(key,owner)


@contextmanager
def leased(key,seconds=180):
    owner=acquire_lease(key,seconds)
    try:yield bool(owner)
    finally:
        if owner:release_lease(key,owner)
