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


def test_research_routes_before_cache_lookup(monkeypatch):
    from app.services import research as service
    from unittest.mock import Mock
    monkeypatch.setattr(service, 'load_catalogs', lambda read: CATALOGS)
    monkeypatch.setattr(service, 'shared_us_quote', lambda symbol: None)
    read = Mock(return_value=None)
    monkeypatch.setattr(service, 'get', read)
    monkeypatch.setattr(service, 'prefer_tw_backup', lambda symbol, cached: {'symbol': symbol})
    assert service.research('6488.TW')['symbol'] == '6488.TWO'
    read.assert_called_once_with('quote:6488.TWO')


def test_batch_quotes_resolve_and_deduplicate(monkeypatch):
    from app.services import research as service
    from unittest.mock import Mock
    catalogs = Mock(return_value=CATALOGS)
    monkeypatch.setattr(service, 'load_catalogs', catalogs)
    read = Mock(return_value={'quote:6488.TWO': {'symbol': '6488.TWO'}})
    monkeypatch.setattr(service, 'get_many', read)
    monkeypatch.setattr(service, 'prefer_tw_backup', lambda symbol, quote, reader: quote)
    monkeypatch.setattr(service, 'mark_cached', lambda quote: quote)
    assert service.quotes_for(['6488', '6488.TW', '6488.TWO']) == [{'symbol': '6488.TWO'}]
    catalogs.assert_called_once()
    assert read.call_args.args[0].count('quote:6488.TWO') == 1
    assert 'quote:6488.TW' not in read.call_args.args[0]


def test_cached_quote_routes_before_read(monkeypatch):
    from app.services import research as service
    from unittest.mock import Mock
    monkeypatch.setattr(service, 'load_catalogs', lambda read: CATALOGS)
    monkeypatch.setattr(service, 'shared_us_quote', lambda symbol: None)
    read = Mock(return_value=None)
    monkeypatch.setattr(service, 'get', read)
    monkeypatch.setattr(service, 'prefer_tw_backup', lambda symbol, cached: cached)
    monkeypatch.setattr(service, 'mark_cached', lambda quote: quote)
    assert service.cached_quote('6488.TW') is None
    read.assert_called_once_with('quote:6488.TWO')


def test_watchlist_legacy_aliases_and_user_isolation(monkeypatch):
    from app.services import watchlist as service
    from app.db import Session, Watch
    monkeypatch.setattr(service, 'load_catalogs', lambda read: CATALOGS)
    with Session.begin() as session:
        session.add_all([Watch(user='identity_alice', symbol='6488.TW'),
                         Watch(user='identity_alice', symbol='6488.TWO'),
                         Watch(user='identity_bob', symbol='6488.TW')])
    assert service.watches('identity_alice') == ['6488.TWO']
    assert service.add('identity_alice', '6488') == '6488.TWO'
    assert len(service.raw_watches('identity_alice')) == 2
    service.remove('identity_alice', '6488')
    assert service.raw_watches('identity_alice') == []
    assert service.raw_watches('identity_bob') == ['6488.TW']
    assert service.add('identity_alice', '6488.TW') == '6488.TWO'
    assert service.raw_watches('identity_alice') == ['6488.TWO']
