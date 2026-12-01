from sqlalchemy import select,delete
from sqlalchemy.exc import IntegrityError
from app.db import Session,Watch,Preference
from app.providers.market import normalize
from app.db import get_many
from app.services.stock_identity import load_catalogs, resolve_input, resolve_stock


def canonical_watches(symbols, catalogs):
    return list(dict.fromkeys(resolve_stock(normalize(s), catalogs) for s in symbols))


def raw_watches(user):
    with Session() as s:
        return list(s.scalars(select(Watch.symbol).where(Watch.user==user).order_by(Watch.symbol)))

def watches(user):
    return canonical_watches(raw_watches(user), load_catalogs(get_many))
def add(user,symbol):
    catalogs=load_catalogs(get_many)
    symbol=resolve_stock(resolve_input(symbol), catalogs)
    existing=canonical_watches(raw_watches(user), catalogs)
    if symbol in existing: return symbol
    if len(existing)>=30: raise ValueError('每人最多追蹤30檔')
    try:
        with Session.begin() as s: s.add(Watch(user=user,symbol=symbol))
    except IntegrityError: pass
    return symbol

def remove(user,symbol):
    catalogs=load_catalogs(get_many)
    target=resolve_stock(resolve_input(symbol), catalogs)
    aliases=[s for s in raw_watches(user) if resolve_stock(normalize(s), catalogs)==target]
    if aliases:
        with Session.begin() as s:
            result = s.execute(delete(Watch).where(Watch.user==user,Watch.symbol.in_(aliases)))
            return target, result.rowcount > 0
    return target, False

def toggle(user,enabled):
    with Session.begin() as s: s.merge(Preference(user=user,enabled=enabled))
def subscribed():
    with Session() as s: return list(s.scalars(select(Preference.user).where(Preference.enabled.is_(True))))
