"""Read-only helpers for date-bound prices and verified company registries."""
import math
import re
import time

MARKETS = ('TW', 'TWO')
REGISTRY_MAX_AGE = 8 * 86400
REGISTRY_SOURCES = {
    'TW': 'https://openapi.twse.com.tw/v1/opendata/t187ap03_L',
    'TWO': 'https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O',
}
CODE = re.compile(r'\d{4}')
PRICE_SOURCES = {
    'TW': ('臺灣證券交易所 TWSE', 'FinMind / TaiwanStockPrice'),
    'TWO': ('證券櫃檯買賣中心 TPEx', 'FinMind / TaiwanStockPrice'),
}


def registry(record, market, now=None):
    """Only fresh, attributable ordinary-stock registry rows establish identity."""
    now = time.time() if now is None else now
    if (not isinstance(record, dict) or market not in MARKETS
            or record.get('source') != REGISTRY_SOURCES[market]
            or record.get('scope') != 'OFFICIAL_COMPANY_REGISTRY'
            or type(record.get('at')) not in (int, float)
            or not 0 <= now-record['at'] <= REGISTRY_MAX_AGE
            or not isinstance(record.get('data'), dict)):
        return {}
    data = record['data']
    if not data or any(not isinstance(code, str) or not CODE.fullmatch(code)
                       or not isinstance(row, dict) or row.get('kind') != 'STOCK'
                       or not isinstance(row.get('name'), str) or not row['name'].strip()
                       for code, row in data.items()):
        return {}
    return data


def verified_market_symbols(read, now=None, read_many=None):
    """Require a reconciled, fresh audit and the exact two registry sets."""
    now = time.time() if now is None else now
    keys=['v26:universe:verified_symbols','v26:universe:audit','official:catalog:TW','official:catalog:TWO']
    docs=read_many(keys) if read_many else {key:read(key,{}) for key in keys}
    record = docs.get(keys[0]) or {}
    audit = docs.get(keys[1]) or {}
    stamp = record.get('at')
    symbols = record.get('symbols')
    if (record.get('verified') is not True or audit.get('verified') is not True
            or record.get('method') != 'OFFICIAL_COMPANY_REGISTRY'
            or audit.get('method') != 'OFFICIAL_COMPANY_REGISTRY'
            or type(stamp) not in (int, float) or not 0 <= now-stamp <= 48*3600
            or audit.get('at') != stamp or not isinstance(symbols, list)):
        return []
    catalogs = {m: registry(docs.get('official:catalog:'+m, {}), m, now) for m in MARKETS}
    if not all(catalogs.values()) or set(catalogs['TW']) & set(catalogs['TWO']):
        return []
    expected = {code+'.'+m for m in MARKETS for code in catalogs[m]}
    if any(not isinstance(s, str) for s in symbols) or len(symbols) != len(expected) or set(symbols) != expected:
        return []
    return sorted(expected)


def positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def date_rows(snapshot, day):
    """A report may have mixed dates or malformed cells; never relabel them."""
    if not isinstance(snapshot, dict):
        return {}
    return {code: dict(row) for code, row in snapshot.items()
            if code != '_meta' and isinstance(code, str)
            and isinstance(row, dict) and row.get('date') == str(day)
            and positive(row.get('close'))}


def merge_date_snapshot(previous, incoming, day):
    """A partial response cannot erase previously observed same-day rows.

    A complete primary response is authoritative and may legitimately remove
    a row. Partial responses can supplement previous rows, not promote the
    result to a complete source merely because enough rows were seen.
    """
    old, new = date_rows(previous, day), date_rows(incoming, day)
    if not new:
        return {**old, '_meta': dict(previous.get('_meta', {}))} if old else {}
    meta = dict(incoming.get('_meta', {}))
    if meta.get('complete') is True:
        result = new
    else:
        result = {**old, **new}
        # A complete previous source is still evidence, but this new response
        # was partial: report that conservatively rather than certify it.
        meta['complete'] = False
        # Same-day "listed without a close" evidence is kept across partial
        # responses (a cut-short file must not erase it); a code that now
        # has a valid close leaves the list.
        kept = {code: d for source in (previous.get('_meta') or {}, incoming.get('_meta') or {})
                for code, d in (source.get('no_close') or {}).items() if d == str(day)}
        no_close = {code: d for code, d in kept.items() if code not in result}
        if no_close:
            meta['no_close'] = no_close
        else:
            meta.pop('no_close', None)
    return {**result, '_meta': meta}


def cached_target_price(symbol, target, *candidates):
    """Use only an exact-date, unadjusted, attributable cached close."""
    market = symbol.rsplit('.', 1)[-1]
    for row in candidates:
        if (isinstance(row, dict) and row.get('symbol') == symbol
                and row.get('date') == str(target)
                and row.get('source') in PRICE_SOURCES.get(market, ())
                and row.get('price_basis') == '未還原收盤價'
                and row.get('data_status') not in ('stale', 'fundamentals_only')
                and positive(row.get('price'))):
            return {'date': str(target), 'close': row['price'],
                    'name': row.get('name') or symbol.split('.')[0],
                    'source': row['source']}
    return None
