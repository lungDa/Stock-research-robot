import time
from pathlib import Path
from urllib.parse import urlsplit

import requests
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from app.api import public
from app.api.server import app
from app.db import put
from app.services.analysis import enrich
from app.services.market_coverage import REGISTRY_SOURCES
from app.services.stock_identity import canonical_symbol
from tests.test_improvements import quote


def test_public_form_shares_quote_and_financial_identity(monkeypatch, taiwan_market):
    for market, code in [('TW', '2330'), ('TWO', '6488')]:
        put('official:catalog:' + market, {
            'at': time.time(), 'source': REGISTRY_SOURCES[market],
            'scope': 'OFFICIAL_COMPANY_REGISTRY',
            'data': {code: {'kind': 'STOCK', 'name': '測試' + code}},
        })
    put('annual:query_result:6488.TWO', {
        'at': time.time(), 'state': 'cached', 'message': '測試快取',
    })
    monkeypatch.setattr(public, 'cached_quote', lambda symbol: enrich(quote(canonical_symbol(symbol))))
    monkeypatch.setattr(public, 'quote_due', lambda data: False)
    with TestClient(app) as client:
        def request(method, url, **kwargs):
            kwargs.pop('timeout', None)
            return client.request(method, urlsplit(url).path, **kwargs)

        monkeypatch.setattr(requests, 'request', request)
        monkeypatch.setattr(requests, 'get', lambda url, **kw: request('GET', url, **kw))
        ui = AppTest.from_file(Path(__file__).resolve().parents[1] / 'streamlit_app.py', default_timeout=15).run()
        assert not ui.exception
        ui.text_input(key='query_symbol').set_value('6488')
        next(button for button in ui.button if button.label == '分析').click().run()
        assert not ui.exception
        assert ui.session_state['result']['symbol'] == '6488.TWO'
        assert ui.session_state['download_symbol'] == '6488.TWO'
        assert ui.session_state['download_result']['symbol'] == '6488.TWO'
        assert ui.session_state['download_result']['state'] == 'cached'
        assert any('6488.TWO' in heading.value for heading in ui.subheader)
