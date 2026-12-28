"""Stage 2: promoted XBRL cash dividends paid in financial:official, after mopsfin in every reader."""
from jobs import refresh_mops_bulk as job
from app.services.bulk_dividends import verified_paid


class DB(dict):
    def as_db(self):
        return {'get': lambda k, d=None: self.get(k, d),
                'get_many': lambda keys: {k: self[k] for k in keys if k in self},
                'put': self.__setitem__, 'put_many': self.update}


def dividends(n, paid=1_000_000, concept='DividendsPaidClassifiedAsFinancingActivities'):
    return {f'{1000 + i}': {'paid': paid, 'signed': -paid, 'concept': concept,
                            'context': 'c', 'filing': f'tifrs-fr1-m1-ci-cr-{1000 + i}-2025Q4.html',
                            'industry': 'x'} for i in range(n)}


def allowed(n):
    return {f'{1000 + i}.TW' for i in range(n)}


def accepted(store, data, verdict='pass', year=2025, at=1.0, by_concept=None):
    store[job.DIVIDEND_KEY.format(year=year)] = {'schema': 1, 'at': at, 'as_of': '2026-12-26', 'data': data}
    store[job.DIVIDEND_AUDIT_KEY.format(year=year)] = {'at': at, 'status': 'stored', 'codes': len(data),
                                                       'verdict': verdict, 'compared': 334, 'agree': 334,
                                                       'by_concept': by_concept or {'financing': {'compared': 334, 'agree': 334}}}


def promote_and_write(store, n=250, **kw):
    updates, retract, report = job.dividend_promotion(store.as_db(), allowed(n), **kw)
    counters = job.write(updates, retract, allowed(n), store.as_db())
    return report, counters


def test_passed_year_fills_absent_fields_with_attributed_values():
    store = DB()
    data = dividends(250)
    data['1001'] = {**data['1001'], 'paid': 0, 'signed': 0}          # explicit zero is a value
    accepted(store, data)
    report, counters = promote_and_write(store)
    assert report['2025'] == {'state': 'promoted', 'codes': 250, 'skipped': 0}
    row = store['financial:official:1000.TW']['rows']['2025']
    assert row['cash_dividends_paid'] == 1_000_000
    assert row['cash_dividends_paid_basis'] == 'reported full-year consolidated cash-flow outflow; TWD'
    meta = row['field_sources']['cash_dividends_paid']
    assert meta['provenance'] == 'MOPS_bulk_tifrs' and meta['statement_scope'] == 'cr' and meta['signed'] == -1_000_000
    assert verified_paid(row, '2025') == 1_000_000
    assert verified_paid(store['financial:official:1001.TW']['rows']['2025'], 2025) == 0
    assert not any(k.startswith('cashflow:official:') for k in store)    # mopsfin is never written
    assert counters['filled'] == 250


def test_held_years_write_and_withdraw_nothing():
    for verdict in ('fail', 'insufficient'):
        store = DB()
        accepted(store, dividends(250), verdict=verdict)
        report, counters = promote_and_write(store)
        assert report['2025'] == 'held:' + verdict
        assert not any(k.startswith('financial:official:') for k in store)
    store = DB()
    accepted(store, dividends(250))
    store[job.DIVIDEND_AUDIT_KEY.format(year=2025)]['at'] = 2.0          # verdict of another snapshot
    assert promote_and_write(store)[0]['2025'] == 'held:snapshot_mismatch'
    # Other years are not promoted at all.
    store = DB()
    accepted(store, dividends(250), year=2024)
    report, _ = promote_and_write(store)
    assert report == {'2025': 'held:no_audit'} and not any(k.startswith('financial:official:') for k in store)


def test_another_source_is_never_overwritten_and_wrong_rows_are_skipped():
    store = DB()
    data = dividends(250)
    data['1002'] = {**data['1002'], 'filing': 'tifrs-fr1-m1-ci-ir-1002-2025Q4.html'}   # individual report
    data['1003'] = {**data['1003'], 'signed': 5}                                       # inflow sign
    accepted(store, data)
    store['financial:official:1000.TW'] = {'rows': {'2025': {
        'currency': 'TWD', 'cash_dividends_paid': 7, 'field_sources': {'cash_dividends_paid': {'provenance': 'user'}}}}}
    report, counters = promote_and_write(store)
    assert report['2025']['skipped'] == 2
    assert store['financial:official:1000.TW']['rows']['2025']['cash_dividends_paid'] == 7
    assert counters['mismatches'] == {'cash_dividends_paid': 1}
    assert 'financial:official:1002.TW' not in store and 'financial:official:1003.TW' not in store


def test_a_code_dropped_from_a_newer_accepted_snapshot_is_retracted_and_withdraw_removes_ours_only():
    store = DB()
    accepted(store, dividends(250))
    promote_and_write(store)
    store['financial:official:1004.TW']['rows']['2025']['eps'] = 3.0       # another field stays
    smaller = dividends(250)
    del smaller['1004']
    accepted(store, smaller, at=2.0)
    promote_and_write(store)
    row = store['financial:official:1004.TW']['rows']['2025']
    assert 'cash_dividends_paid' not in row and 'cash_dividends_paid_basis' not in row and row['eps'] == 3.0
    report, counters = promote_and_write(store, withdraw=(2025,))
    assert report == {'2025': 'withdrawn'}
    assert all('cash_dividends_paid' not in (store.get(f'financial:official:{1000 + i}.TW') or {})
               .get('rows', {}).get('2025', {}) for i in range(250))
    assert counters['retracted'] == 249


def test_readers_put_the_archive_after_mopsfin():
    from app.services.multifactor import annual_rows
    store = DB()
    accepted(store, dividends(250))
    promote_and_write(store)
    docs = dict(store)
    rows = annual_rows('u', '1000.TW', documents=docs)
    assert rows['2025']['cash_dividends_paid'] == 1_000_000
    assert rows['2025']['field_sources']['cash_dividends_paid']['provenance'] == 'MOPS_bulk_tifrs'
    docs['cashflow:official:1000.TW'] = {'rows': {'2025': {
        'cash_dividends_paid': 999_000, 'cash_dividends_paid_basis': 'm', 'currency': 'TWD',
        'field_sources': {'cash_dividends_paid': {'provenance': 'MOPSFIN_cash_flow_annual'}}}}}
    rows = annual_rows('u', '1000.TW', documents=docs)
    assert rows['2025']['cash_dividends_paid'] == 999_000                  # mopsfin first


def test_verified_paid_rejects_unattributed_values():
    row = {'cash_dividends_paid': 5, 'field_sources': {'cash_dividends_paid': {
        'provenance': 'MOPS_bulk_tifrs', 'basis': 'reported_full_year_cash_dividend_outflow', 'unit': 'TWD',
        'url': 'https://x', 'period_start': '2025-01-01', 'period_end': '2025-12-31', 'statement_scope': 'cr'}}}
    assert verified_paid(row, 2025) == 5
    assert verified_paid(row, 2024) is None
    assert verified_paid({**row, 'currency': 'USD'}, 2025) is None
    assert verified_paid({**row, 'cash_dividends_paid': -1}, 2025) is None
    other = {**row, 'field_sources': {'cash_dividends_paid': {**row['field_sources']['cash_dividends_paid'],
                                                              'provenance': 'user'}}}
    assert verified_paid(other, 2025) is None


def test_mopsfin_spends_no_request_on_a_promoted_year(monkeypatch):
    import time
    from jobs import refresh_cash_dividends as cash
    from app.db import put, get_many
    put('financial:official:2330.TW', {'rows': {'2025': {
        'cash_dividends_paid': 5, 'field_sources': {'cash_dividends_paid': {
            'provenance': 'MOPS_bulk_tifrs', 'basis': 'reported_full_year_cash_dividend_outflow', 'unit': 'TWD',
            'url': 'https://x', 'period_start': '2025-01-01', 'period_end': '2025-12-31', 'statement_scope': 'cr'}}}}})
    groups = [('market', ['2330.TW', '2317.TW'], 20)]
    picked = cash._select_candidates(groups, 2025, time.time(), time.monotonic() + 60, 20, get_many)
    assert picked == ['2317.TW']
    assert cash._select_candidates(groups, 2024, time.time(), time.monotonic() + 60, 20, get_many) == ['2330.TW', '2317.TW']


def test_cash_status_shows_the_archive_after_mopsfin(monkeypatch):
    from app.db import put
    from app.services import query_fundamentals as qf
    from datetime import datetime
    from app.services.freshness import TAIPEI
    monkeypatch.setattr(qf, 'local_now', lambda: datetime(2026, 12, 28, 9, tzinfo=TAIPEI))
    put('financial:official:2330.TW', {'rows': {'2025': {
        'cash_dividends_paid': 5, 'cash_dividends_paid_basis': 'b', 'field_sources': {'cash_dividends_paid': {
            'provenance': 'MOPS_bulk_tifrs', 'basis': 'reported_full_year_cash_dividend_outflow', 'unit': 'TWD',
            'url': 'https://x', 'period_start': '2025-01-01', 'period_end': '2025-12-31', 'statement_scope': 'cr'}}}}})
    year = qf.cash_status('2330.TW')['years'][0]
    assert (year['year'], year['value'], year['state'], year['source']) == (2025, 5, 'available', 'https://x')
    put('cashflow:official:2330.TW', {'rows': {'2025': {'cash_dividends_paid': 4, 'source_url': 'https://m'}}})
    assert qf.cash_status('2330.TW')['years'][0]['value'] == 4


def test_only_concepts_that_passed_on_their_own_are_promoted():
    store = DB()
    data = dividends(250)
    data['1005'] = {**data['1005'], 'concept': 'DividendsPaidClassifiedAsOperatingActivities'}
    accepted(store, data, by_concept={'financing': {'compared': 334, 'agree': 334},
                                      'operating': {'compared': 3, 'agree': 3}})
    report, _ = promote_and_write(store)
    assert report['2025'] == {'state': 'promoted', 'codes': 249, 'skipped': 1}
    assert 'financial:official:1005.TW' not in store


def test_filing_must_be_this_companys_consolidated_report_for_the_year_and_snapshot_needs_a_stamp():
    store = DB()
    data = dividends(250)
    data['1006'] = {**data['1006'], 'filing': 'tifrs-fr1-m1-ci-cr-9999-2025Q4.html'}
    data['1007'] = {**data['1007'], 'filing': 'tifrs-fr1-m1-ci-cr-1007-2024Q4.html'}
    accepted(store, data)
    assert promote_and_write(store)[0]['2025']['skipped'] == 2
    store = DB()
    accepted(store, dividends(250), at=None)
    assert promote_and_write(store)[0]['2025'] == 'held:snapshot_mismatch'


def test_a_non_numeric_value_already_stored_is_never_replaced():
    store = DB()
    accepted(store, dividends(250))
    store['financial:official:1008.TW'] = {'rows': {'2025': {'currency': 'TWD', 'cash_dividends_paid': 'n/a'}}}
    _, counters = promote_and_write(store)
    assert store['financial:official:1008.TW']['rows']['2025']['cash_dividends_paid'] == 'n/a'
    assert counters['incomparable'] == 1


def test_a_non_numeric_cash_flow_value_blocks_the_pair():
    counters = {'filled': 0, 'revised': 0, 'retracted': 0, 'incomparable': 0, 'pair_conflicts': 0, 'mismatches': {}}
    doc = {'rows': {'2025': {'currency': 'TWD', 'operating_cash_flow': 'n/a'}}}
    meta = {'provenance': 'MOPS_bulk_tifrs', 'filing': 'f', 'url': 'https://x', 'as_of': 'd',
            'period_start': '2025-01-01', 'period_end': '2025-12-31'}
    job.merge(doc, 2025, {'operating_cash_flow': (10, meta), 'capital_expenditure': (4, meta)}, [], counters)
    row = doc['rows']['2025']
    assert row['operating_cash_flow'] == 'n/a' and 'capital_expenditure' not in row
    assert counters['incomparable'] == 1
