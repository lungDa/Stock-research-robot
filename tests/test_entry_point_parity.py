"""Same stocks, same moment, same rules: every entry point must give the same rating.

Goes through the real routes (signed-in and public API, LINE command, Streamlit page) and the
real Top 10 collector on one seeded database, not through the shared function directly.
"""
import copy
import random
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app.db import get, put
from app.services.freshness import local_now
from app.services.market_coverage import REGISTRY_SOURCES
from app.services.multifactor import DEFAULT, MOPS_YIELD_BASIS, FY_DIVIDEND, settings_for
from app.services.trading_calendar import expected_close, session
from tests.test_price_integrity import calendar, feeds, stored

TOKEN = {'Authorization': 'Bearer ' + 'a' * 24}
USER = 'Ualice'
SYMBOLS = [f'{1101 + i}.{"TWO" if i % 3 == 0 else "TW"}' for i in range(40)]


@pytest.fixture(autouse=True)
def no_downloads(monkeypatch):
    """A cached quote is current here; any attempt to fetch one is a seeding error."""
    import app.services.research as research
    monkeypatch.setattr(research, 'fetch', Mock(side_effect=AssertionError('unexpected download')))


def sessions(count):
    year = local_now().year
    for y in range(year - 1, year + 1):
        put(f'recommendations:calendar:{y}', calendar(y))
    day, days = expected_close(local_now(), get), []
    while len(days) < count:
        if session(day, get):
            days.append(str(day))
        day -= timedelta(days=1)
    return days[::-1]


def annual(rng, year):
    row = {'eps': rng.choice([5.0, 5.0, 3.0, 0.5, -1.0]), 'roe_pct': rng.choice([20.0, 18.0, 16.0, 9.0]),
           'revenue': 1e9 * rng.choice([1.02, 1.08, 1.12]) ** (year - 2000), 'cash_dividend_per_share': 3.0,
           'cash_yield_pct': rng.choice([6.0, 7.0, 5.5, 2.0]), 'currency': 'TWD',
           'field_sources': {'cash_yield_pct': {'yield_basis': MOPS_YIELD_BASIS},
                             'cash_dividend_per_share': {'basis': FY_DIVIDEND}}}
    if rng.random() < .97:
        row.update(operating_cash_flow=300.0, capital_expenditure=rng.choice([50.0, 120.0]), cash_dividends_paid=100.0)
    return row


def seed():
    rng = random.Random(20261231)
    days = sessions(80)
    last = local_now().year - 1
    index = {'TW': {}, 'TWO': {}}
    for symbol in SYMBOLS:
        code, market = symbol.split('.')
        good = rng.random() < .4   # Enough passing stocks, otherwise every grade would be 觀望.
        price, history = 50.0, []
        for day in days:
            price = round(price * (1 + (.002 if good else rng.uniform(-.02, .02))), 2)
            history.append({'date': day, 'close': price, 'volume': 1000.0})
        rows = {str(y): annual(random.Random(1) if good else rng, y) for y in range(last - 11, last + 1)}
        if good:
            for y, row in rows.items():
                row.update(eps=5.0, roe_pct=20.0, cash_yield_pct=6.0, revenue=1e9 * 1.1 ** (int(y) - 2000),
                           operating_cash_flow=300.0, capital_expenditure=50.0, cash_dividends_paid=100.0)
        if rng.random() < .15:
            rows[str(last - 2)].pop('eps')
        put('financial:official:' + symbol, {'rows': {y: {k: row[k] for k in ('eps', 'roe_pct')} for y, row in rows.items()
                                                      if 'eps' in row}})
        put('annual:shared:' + symbol, {'rows': rows})
        if rng.random() < .3:
            put(f'annual:{USER}:{symbol}', {str(last): {'eps': rng.choice([9.0, -2.0]), 'source_url': 'https://example.test'}})
        put('quote:' + symbol, {'symbol': symbol, 'name': '測試' + code, 'kind': 'STOCK', 'currency': 'TWD', 'price': price,
                                'date': days[-1], 'history': history, 'cached_at': time.time(), 'data_status': 'partial',
                                'price_basis': '未還原收盤價', 'warnings': [], 'source': 'fixture', 'volume_ratio': 1.0})
        index[market][code] = {'name': '測試' + code, 'fields': {'kind': {'value': 'STOCK', 'as_of': days[-1], 'source': 'https://example.test'}}}
        for key, doc in stored(feeds(history), symbol).items():
            if key.startswith('corporate:feed:') and rng.random() > .1:   # Some stay unadjusted.
                put(key, doc)
            elif key.startswith('corporate:catalog:'):
                put(key, {**doc, 'events': {}})
    for market, rows in index.items():
        put('fundamentals:index:' + market, rows)
        put('official:catalog:' + market, {'source': REGISTRY_SOURCES[market], 'scope': 'OFFICIAL_COMPANY_REGISTRY',
                                           'at': time.time(), 'data': {c: {'kind': 'STOCK', 'name': r['name']} for c, r in rows.items()}})
    return days[-1]


def verdict(data):
    rating = data['rating']
    return (rating['grade'], rating['score'], rating['coverage'],
            tuple((c['metric'], None if c['value'] is None else round(c['value'], 9), c['passed'], c.get('through_year'))
                  for c in rating['checks']))


def api_verdicts(path, headers=None):
    from app.api.server import app
    client = TestClient(app)
    out = {}
    for symbol in SYMBOLS:
        response = client.get(path + symbol, headers=headers or {})
        assert response.status_code == 200, response.text
        out[symbol] = verdict(response.json())
    return out


def line_grades(monkeypatch, personal):
    from app.channels import commands
    seen = {}
    render = commands.format_quote
    monkeypatch.setattr(commands, 'can_use_personal', lambda user: personal)
    monkeypatch.setattr(commands, 'format_quote', lambda d: seen.update({d['symbol']: verdict(d)}) or render(d))
    for symbol in SYMBOLS:
        text = commands.handle(USER, '查詢 ' + symbol.split('.')[0])
        assert '規則分級 ' + seen[symbol][0] in text and f'完整度 {seen[symbol][2]}%' in text
    return seen


def top10_verdicts(user, day):
    from app.services.market_recommendations import collect
    from app.services.multifactor import evaluate
    snapshots = {m: {'_meta': {'complete': True}} for m in ('TW', 'TWO')}
    for symbol in SYMBOLS:
        code, market = symbol.split('.')
        snapshots[market][code] = {'date': day, 'close': get('quote:' + symbol)['price'], 'name': code}
    items, stats = collect(SYMBOLS, snapshots, day, user, time.monotonic() + 60)
    assert stats['stock_quotes'] == len(SYMBOLS)
    return {d['symbol']: verdict({'rating': evaluate(d, settings_for(user), rows)}) for d, rows in items}


def test_api_line_ratings_and_top10_agree_for_the_same_user(monkeypatch):
    day = seed()
    config = copy.deepcopy(DEFAULT)
    config['stock_rules'][2]['threshold'] = 4.5          # A personal rule set, not the default.
    put('strategy:' + USER, config)
    signed_in = api_verdicts('/quote/', TOKEN)
    assert {v[0] for v in signed_in.values()} >= {'強力買', '觀望', '資料不足'}   # The sample must discriminate.
    from app.services.watchlist import add
    from app.api.server import app
    for symbol in SYMBOLS[:20]:
        add(USER, symbol)
    ratings = {d['symbol']: verdict(d) for d in TestClient(app).get('/ratings', headers=TOKEN).json()}
    assert len(ratings) == 20 and all(ratings[s] == signed_in[s] for s in ratings)
    assert line_grades(monkeypatch, personal=True) == signed_in
    assert top10_verdicts(USER, day) == signed_in


def test_public_page_and_line_without_personal_access_agree(monkeypatch):
    seed()
    public = api_verdicts('/public/quote/')
    assert line_grades(monkeypatch, personal=False) == public
    assert public != api_verdicts('/quote/', TOKEN)       # Personal imports really change the outcome.


def test_streamlit_shows_the_api_rating_unchanged(monkeypatch):
    import requests
    from streamlit.testing.v1 import AppTest
    from app.api.server import app
    seed()
    client = TestClient(app)

    def request(method, url, **kwargs):
        path = '/' + url.split('/', 3)[3]
        if '/fundamentals/' in path:
            response = Mock(status_code=200)
            response.json.return_value = {'state': 'cached', 'message': ''}
            return response
        return client.request(method, path, json=kwargs.get('json'))
    monkeypatch.setattr(requests, 'request', request)
    maintenance = Mock(status_code=200)
    maintenance.json.return_value = {'maintenance': False}
    monkeypatch.setattr(requests, 'get', lambda url, **kwargs: maintenance)
    for symbol in SYMBOLS[:6]:
        page = AppTest.from_file(str(Path(__file__).parents[1] / 'streamlit_app.py'), default_timeout=30)
        page.run()
        page.text_input[0].set_value(symbol)
        page.button(key='FormSubmitter:query-分析').click().run()
        assert not page.exception
        rating = client.get('/public/quote/' + symbol).json()['rating']
        table = next(t.value for t in page.dataframe if '門檻' in t.value.columns)
        shown = [None if v != v else v for v in table['實際值']]
        assert [None if v is None else round(v, 9) for v in shown] == \
               [None if c['value'] is None else round(c['value'], 9) for c in rating['checks']]
        text = ' '.join(str(e.value) for kind in (page.markdown, page.metric, page.subheader, page.success, page.warning, page.info, page.error)
                        for e in kind)
        assert rating['grade'] in text
