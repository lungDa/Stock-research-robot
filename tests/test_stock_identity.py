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
    monkeypatch.setattr('app.services.stock_identity.load_catalogs', lambda read: CATALOGS)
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
    monkeypatch.setattr('app.services.stock_identity.load_catalogs', catalogs)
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
    monkeypatch.setattr('app.services.stock_identity.load_catalogs', lambda read: CATALOGS)
    monkeypatch.setattr(service, 'shared_us_quote', lambda symbol: None)
    read = Mock(return_value={})
    monkeypatch.setattr(service, 'get_many', read)
    monkeypatch.setattr(service, 'get', Mock(side_effect=AssertionError('single read')))
    monkeypatch.setattr(service, 'prefer_tw_backup', lambda symbol, cached, read: cached)
    monkeypatch.setattr(service, 'mark_cached', lambda quote: quote)
    assert service.cached_quote('6488.TW') is None
    read.assert_called_once_with(['quote:6488.TWO', 'twdaily:quote:6488.TWO',
                                  'annual:feed:6488.TWO:TaiwanStockPrice'])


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


def test_line_api_and_financial_status_share_market(monkeypatch):
    from fastapi.testclient import TestClient
    from app.api.server import app
    from app.channels.commands import handle
    from app.db import put
    from tests.test_api import A
    import time

    for market, codes in CATALOGS.items():
        put('official:catalog:' + market, {
            'at': time.time(), 'source': REGISTRY_SOURCES[market],
            'scope': 'OFFICIAL_COMPANY_REGISTRY',
            'data': {code: {'kind': 'STOCK', 'name': '測試' + code} for code in codes},
        })
    with TestClient(app) as client:
        assert client.post('/watchlist', headers=A, json={'symbol': '測試6488'}).json() == {'symbol': '6488.TWO'}
        for prefix, headers in [('/public', {}), ('', A)]:
            response = client.get(prefix + '/fundamentals/status/6488.TW', headers=headers)
            assert response.status_code == 200
            assert response.json()['symbol'] == '6488.TWO'
        assert handle('Ualice', '取消追蹤6488') == '已取消追蹤 6488／上櫃'
        assert handle('Ualice', '取消追蹤6488') == '追蹤清單中沒有 6488／上櫃'
        assert client.get('/watchlist', headers=A).json() == []


def test_financial_feeds_use_one_shared_read(monkeypatch):
    from unittest.mock import Mock
    from app.services import query_fundamentals as finance
    key = 'annual:feed:6488.TWO:' + finance.TW_DATASETS[0]
    read = Mock(return_value={key: {'status': 'ok', 'records': [{'date': '2026-10-01'}]}})
    monkeypatch.setattr(finance, 'get_many', read)
    status = finance.feed_status('6488.TWO')
    assert read.call_count == 1
    assert status['available_feeds'] == 1
    assert status['total_feeds'] == len(finance.TW_DATASETS)
    assert status['feeds'][0]['latest_record_date'] == '2026-10-01'


def test_letter_only_taiwan_names_resolve_and_us_tickers_do_not_look_up(monkeypatch):
    from app.services import stock_identity as service
    reads = []

    def read(keys):
        reads.append(keys)
        return {'official:catalog:TW': {'data': {'3673': {'name': 'TPK-KY'}, '6902': {'name': 'GOGOLOOK'}}},
                'official:catalog:TWO': {'data': {'6741': {'name': '91APP*-KY'}}}}
    monkeypatch.setattr(service, 'get_many', read)
    assert service.resolve_input('tpk-ky') == '3673.TW'
    assert service.resolve_input('GOGOLOOK') == '6902.TW'
    assert service.resolve_input('91APP-KY') == '6741.TWO'
    assert len(reads) == 3
    for ticker in ('AAPL', 'GOOGL', 'BRK-B', '2330', '6488.TWO'):
        service.resolve_input(ticker)
    assert len(reads) == 3
    assert service.resolve_input('UNKNOWNX') == 'UNKNOWNX'   # As before: left to the quote source.
