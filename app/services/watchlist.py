from sqlalchemy import select,delete
from sqlalchemy.exc import IntegrityError
from app.db import Session,Watch,Preference
from app.db import get_many
from app.services.stock_identity import canonical_symbols, load_catalogs, resolve_input, resolve_stock


def raw_watches(user):
    with Session() as s:
        return list(s.scalars(select(Watch.symbol).where(Watch.user==user).order_by(Watch.symbol)))

def watches(user):
    return canonical_symbols(raw_watches(user), load_catalogs(get_many))


def watched_symbols(users):
    """Same list as ``[s for u in users for s in watches(u)]``, for batch jobs.

    One watchlist query per 500 users and one catalog read in total, instead of
    one watchlist query and one catalog read per user."""
    users=list(users)
    if not users:return []
    rows={}
    with Session() as s:
        for start in range(0,len(users),500):
            for user,symbol in s.execute(select(Watch.user,Watch.symbol)
                                         .where(Watch.user.in_(users[start:start+500]))
                                         .order_by(Watch.user,Watch.symbol)):
                rows.setdefault(user,[]).append(symbol)
    catalogs=load_catalogs(get_many)
    return [symbol for user in users for symbol in canonical_symbols(rows.get(user,[]),catalogs)]
def add(user,symbol):
    catalogs=load_catalogs(get_many)
    symbol=resolve_stock(resolve_input(symbol), catalogs)
    existing=canonical_symbols(raw_watches(user), catalogs)
    if symbol in existing: return symbol
    if len(existing)>=30: raise ValueError('每人最多追蹤30檔')
    try:
        with Session.begin() as s: s.add(Watch(user=user,symbol=symbol))
    except IntegrityError: pass
    return symbol

def remove(user,symbol):
    catalogs=load_catalogs(get_many)
    target=resolve_stock(resolve_input(symbol), catalogs)
    aliases=[s for s in raw_watches(user) if resolve_stock(resolve_input(s), catalogs)==target]
    if aliases:
        with Session.begin() as s:
            result = s.execute(delete(Watch).where(Watch.user==user,Watch.symbol.in_(aliases)))
            return target, result.rowcount > 0
    return target, False

def toggle(user,enabled):
    with Session.begin() as s: s.merge(Preference(user=user,enabled=enabled))
def subscribed():
    with Session() as s: return list(s.scalars(select(Preference.user).where(Preference.enabled.is_(True))))
