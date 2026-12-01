"""Resolve ordinary Taiwan stock identity using existing verified registry records."""
from app.services.market_coverage import MARKETS, registry


def resolve_stock(symbol, catalogs):
    """Correct a market suffix only with two valid, non-conflicting registries.

    Unknown codes retain their legacy spelling; callers must not treat that
    fallback as verified identity. ETFs and foreign symbols are unchanged.
    """
    code, sep, market = symbol.partition('.')
    if len(code) != 4 or not code.isascii() or not code.isdigit():
        return symbol
    if sep and market not in MARKETS:
        return symbol
    if not all(catalogs.get(m) for m in MARKETS):
        return symbol
    matches = [m for m in MARKETS if code in catalogs[m]]
    if len(matches) == 1:
        return code + '.' + matches[0]
    if len(matches) > 1:
        raise ValueError('Conflicting official stock markets')
    return symbol


def load_catalogs(read_many, now=None):
    keys = ['official:catalog:' + m for m in MARKETS]
    records = read_many(keys)
    return {m: registry(records.get(key), m, now)
            for m, key in zip(MARKETS, keys)}
