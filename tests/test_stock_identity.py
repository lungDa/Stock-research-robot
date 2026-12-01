import pytest
from app.services.stock_identity import resolve_stock, load_catalogs
from app.services.market_coverage import REGISTRY_SOURCES

CATALOGS = {'TW': {'2330': {}}, 'TWO': {'6488': {}}}

@pytest.mark.parametrize('symbol,expected', [
    ('6488.TW', '6488.TWO'), ('6488', '6488.TWO'),
    ('2330.TWO', '2330.TW'), ('2330.TW', '2330.TW'),
    ('AAPL', 'AAPL'), ('0050.TW', '0050.TW'), ('9999.TW', '9999.TW'),
])
def test_resolve(symbol, expected):
    assert resolve_stock(symbol, CATALOGS) == expected

def test_partial_catalog_preserves_legacy():
    assert resolve_stock('6488.TW', {'TWO': {'6488': {}}}) == '6488.TW'

def test_conflict_rejected():
    with pytest.raises(ValueError, match='Conflicting'):
        resolve_stock('6488.TW', {'TW': {'6488': {}}, 'TWO': {'6488': {}}})

def test_catalog_validation():
    records = {'official:catalog:' + m: {
        'source': REGISTRY_SOURCES[m], 'scope': 'OFFICIAL_COMPANY_REGISTRY',
        'at': 100, 'data': {code: {'kind': 'STOCK', 'name': code}
                           for code in CATALOGS[m]}}
        for m in CATALOGS}
    assert resolve_stock('6488.TW', load_catalogs(lambda keys: records, 101)) == '6488.TWO'
    assert resolve_stock('6488.TW', load_catalogs(lambda keys: records, 9999999)) == '6488.TW'
