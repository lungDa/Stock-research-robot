"""The nightly research archive: official data only, first write wins, never in the way of a push."""
import time
from datetime import datetime

import pytest

from app.db import claim, get, put
from app.services import factor_archive as archive
from app.services.freshness import TAIPEI
from app.services.multifactor import DEFAULT

NOW = datetime(2026, 11, 24, 19, 30, tzinfo=TAIPEI)
KEY = archive.FACTORS + '2026-11-24'


def _rows(**changes):
    row = {'eps': 3, 'roe_pct': 20, 'cash_yield_pct': 6, 'cash_dividend_per_share': 2,
           'operating_cash_flow': 10, 'capital_expenditure': 2, 'cash_dividends_paid': 4, 'currency': 'TWD'}
    return {str(y): {**row, 'revenue': 100 * 1.1 ** (y - 2010), **changes} for y in range(2010, 2026)}


def _item(symbol, rows, price=50):
    return ({'symbol': symbol, 'kind': 'STOCK', 'price': price, 'date': '2026-11-24', 'ma20': None, 'ma60': None,
             'data_status': 'partial'}, rows)


def _keep(items, listed=0, **extra):
    from app.services.market_coverage import REGISTRY_SOURCES
    codes = None if listed else [data['symbol'].split('.')[0] for data, _ in items]
    for market, names in (('TW', codes or range(1101, 1101 + listed)), ('TWO', [6488])):
        put('official:catalog:' + market, {
            'source': REGISTRY_SOURCES[market], 'scope': 'OFFICIAL_COMPANY_REGISTRY', 'at': time.time(),
            'data': {str(code): {'kind': 'STOCK', 'name': 'x'} for code in names}})
    return archive.keep_factors([*items, _item('6488.TWO', _rows())], {'stock_quotes': 2}, target='2026-11-24',
                                now=NOW, scored_at=NOW.isoformat(), **extra)


def test_archive_keeps_scores_values_and_gaps_as_seen():
    assert _keep([_item('2330.TW', _rows()), _item('1101.TW', _rows(roe_pct=5))],
                 missing_prices=['9999.TW']) == 'kept'
    saved = get(KEY)
    row = dict(zip(saved['columns'], saved['stocks']['2330.TW']))
    values = dict(zip(saved['metrics'], row['values']))
    assert row['close'] == 50 and row['fundamental'] == 100 and row['technical'] is None
    assert values['eps_latest'] == 3 and values['fcf_coverage'] == 2 and values['revenue_cagr'] == 10
    assert values['price_ma20'] is None
    assert saved['stocks']['1101.TW'][1] == 87.5   # One of eight equal conditions fails.
    assert saved['missing_prices'] == ['9999.TW'] and saved['as_of'] == '2026-11-24'


def test_first_write_wins():
    assert _keep([_item('2330.TW', _rows())]) == 'kept'
    assert _keep([_item('2330.TW', _rows(eps=99))]) == 'already_kept'
    assert get(KEY)['stocks']['2330.TW'][3][0] == 3


def test_personal_settings_and_imports_stay_out():
    assert _keep([_item('2330.TW', _rows(eps=99))], public_rows={'2330.TW': _rows()}) == 'kept'
    assert get(KEY)['stocks']['2330.TW'][3][0] == 3
    assert get(KEY)['config_hash'] == archive.config_hash(DEFAULT)


def test_thin_market_is_not_kept_and_errors_never_escape(monkeypatch):
    # One priced stock of 20 listed: a run that lost its universe must not take the day's slot.
    assert _keep([_item('1101.TW', _rows())], listed=20) == 'incomplete'
    # Stocks outside the official list do not make up for missing ones.
    assert _keep([_item(f'{code}.TW', _rows()) for code in range(3000, 3030)], listed=20) == 'incomplete'
    assert get(KEY) is None

    def broken(*args):
        raise RuntimeError('db')
    monkeypatch.setattr(archive, 'claim', broken)
    assert _keep([_item('2330.TW', _rows())]) == 'failed_RuntimeError'
    assert archive.keep(archive.DEFENSIVE, '2026-11-24', {}) == 'failed_RuntimeError'


def test_retention_job_never_covers_the_archive():
    from jobs.maintenance import RETENTION
    assert not any(archive.FACTORS.startswith(prefix) or prefix.startswith('research:') for prefix in RETENTION)


def test_claim_with_a_limit_still_refuses_a_second_write():
    assert claim('x:1', {'a': 1}, 5) is True and claim('x:1', {'a': 2}, 5) is False
    assert get('x:1') == {'a': 1}


def test_collect_separates_a_users_imports():
    from datetime import date
    from app.services.market_recommendations import collect
    put('fundamentals:index:TW', {'2330': {'fields': {'kind': {'value': 'STOCK'}}}})
    put('financial:official:2330.TW', {'rows': _rows()})
    put('annual:u1:2330.TW', {'2025': {'eps': 99}})
    snapshots = {'TW': {'2330': {'date': '2026-11-24', 'close': 50}}}
    items, stats = collect(['2330.TW'], snapshots, date(2026, 11, 24), 'u1', time.monotonic() + 30)
    assert items[0][1]['2025']['eps'] == 99 and stats['public_rows']['2330.TW']['2025']['eps'] == 3


@pytest.mark.parametrize('slot, dry_run, missing, expected', [
    ('evening', False, False, True), ('morning', False, False, False),
    ('evening', True, False, False), ('evening', False, True, False)])
def test_only_the_complete_evening_send_queues_an_archive(monkeypatch, slot, dry_run, missing, expected):
    from datetime import date
    from jobs import recommend
    order = []
    monkeypatch.setattr('jobs.refresh_universe.build', lambda: None)
    monkeypatch.setattr('app.providers.universe.load', lambda: ['2330.TW'])
    put('fundamentals:index:TW', {'2330': {'fields': {'kind': {'value': 'STOCK'}}}})
    day = '2026-11-24'
    market = {'TW': {'2330': {'date': day, 'close': 50}}, 'TWO': {'6488': {'date': '2026-11-20' if missing else day, 'close': 9}}}
    out = {'reports': []}
    recommend._run_top10(['u1'], date(2026, 11, 24), slot, date(2026, 11, 24), NOW, dry_run, time.monotonic() + 30,
                         lambda: market, lambda *a: order.append('push'), lambda: None, out)
    assert order == ['push'] and [name for name, _ in out.get('archive', [])] == (['factors'] if expected else [])
    assert get(archive.FACTORS + day) is None   # Written by run(), after every push.


def test_four_mode_archive_holds_every_candidate(monkeypatch):
    from datetime import date
    from jobs import recommend
    rows = [{'symbol': '2330.TW', 'fundamental_score': 80.0, 'technical_score': 50.0}]

    def report(user, day, *, snapshots, deadline, candidates):
        candidates.extend(rows)
        return {'rankings': {'combined': [{'symbol': '2330.TW'}]}, 'as_of': day}
    monkeypatch.setattr('app.day_trader.reporting.refresh_cached', report)
    monkeypatch.setattr(recommend, 'four_payload', lambda *a: 'text')
    out = {'inputs': {}, 'rows': {}, 'reports': 0, 'build_failed': 0}
    for slot in ('morning', 'evening'):
        recommend._run_four(['u1'], date(2026, 11, 24), slot, date(2026, 11, 24), False, time.monotonic() + 30,
                            dict, lambda *a: None, out)
        for _, write in out.get('archive', []):
            assert write() == 'kept'
        saved = get(archive.FOUR + 'u1:2026-11-24')
        assert (saved is None) if slot == 'morning' else saved['candidates'] == rows


def test_database_reads_do_not_grow_with_the_number_of_stocks(monkeypatch):
    # 2026-12-31: every stock read the trading calendar again, and the first archive run was
    # still at it 15 minutes after the push, when the job hit its time limit.
    import app.db
    reads, real = [], app.db.get
    monkeypatch.setattr(app.db, 'get', lambda *a, **k: reads.append(a[0]) or real(*a, **k))
    assert _keep([_item(f'{code}.TW', _rows()) for code in range(1101, 1131)]) == 'kept'
    assert len(reads) <= 5, reads[:8]


def test_archive_gives_up_when_it_takes_too_long(monkeypatch):
    monkeypatch.setattr(archive, 'BUILD_SECONDS', -1)
    assert _keep([_item('2330.TW', _rows())]) == 'failed_TimeoutError'
    assert get(KEY) is None
