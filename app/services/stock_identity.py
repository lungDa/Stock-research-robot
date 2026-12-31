"""Resolve ordinary Taiwan stock identity using existing verified registry records."""
import unicodedata
from app.db import get_many
from app.providers.market import normalize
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


ALIASES={'台積電':'2330.TW','中華電':'2412.TW','中華電信':'2412.TW','鴻海':'2317.TW','台達電':'2308.TW','聯發科':'2454.TW','元大台灣50':'0050.TW','元大台灣五十':'0050.TW','元大高股息':'0056.TW','國泰永續高股息':'00878.TW','富邦台50':'006208.TW'}

def _plain(name):
    """Names compare without case, the exchange's '*' (non-10-dollar par) mark, or 臺/台."""
    return str(name).strip().upper().replace('*','').replace('臺','台')

def resolve_input(value):
    value=unicodedata.normalize('NFKC',value).strip().replace('臺','台')
    # Some Taiwan names are plain letters (TPK-KY, GOGOLOOK, LINEPAY). US tickers have at most five
    # letters and no "-KY", so only such input is worth a name lookup.
    letters=value.isascii()
    if letters and not (value.upper().endswith('-KY') or (value.isalpha() and len(value)>5)):
        return normalize(value)
    if value in ALIASES:return ALIASES[value]
    matches=set();wanted=_plain(value)
    keys = {prefix + market: market for market in MARKETS
            for prefix in ('official:catalog:', 'official:snapshot:', 'fundamentals:index:')}
    for key, record in get_many(keys).items():
        if not isinstance(record, dict):
            continue
        rows = record.get('data', record)
        if not isinstance(rows, dict):
            continue
        for code, row in rows.items():
            if code != '_meta' and isinstance(row, dict) and _plain(row.get('name', '')) == wanted:
                matches.add(code + '.' + keys[key])
    if len(matches)==1:return next(iter(matches))
    if len(matches)>1:raise ValueError('名稱對應多個標的，請指定代號：'+'、'.join(sorted(matches)))
    if letters:return normalize(value)
    raise ValueError('尚無法確認這個名稱，請提供股票代號，例如2330或6488.TWO。')


def canonical_symbols(values, catalogs=None):
    symbols = [resolve_input(value) for value in values]
    if catalogs is None:
        needs_catalog = any(symbol.endswith(('.TW', '.TWO')) and len(symbol.partition('.')[0]) == 4
                            for symbol in symbols)
        catalogs = load_catalogs(get_many) if needs_catalog else {}
    return list(dict.fromkeys(resolve_stock(symbol, catalogs) for symbol in symbols))


def canonical_symbol(value):
    return canonical_symbols([value])[0]
