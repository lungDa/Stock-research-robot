"""ETF distributions kept as a shadow and checked against the exchanges' ex-dividend tables."""
from datetime import date
from types import SimpleNamespace

from app.db import get, init_db, put
from jobs import refresh_etf_dividends as job

TODAY = date(2027, 1, 5)
BUDGET = SimpleNamespace(DAILY=300, DEFENSIVE=120, FOREGROUND=60, ETF_DIVIDENDS=60)
LISTED = [{'基金代號': f'00{n}', '基金類型': '國內成分證券指數股票型基金'} for n in range(600, 760)] + [
    {'基金代號': '00939', '基金類型': '國內成分證券指數股票型基金'},
    {'基金代號': '00636K', '基金類型': '國外成份/加掛外幣證券指數股票型基金'}]
OTC = [{'SecuritiesCompanyCode': f'00{n}B'} for n in range(800, 860)] + [
    {'SecuritiesCompanyCode': '00950B'}, {'SecuritiesCompanyCode': '00687C'}, {'SecuritiesCompanyCode': '6488'}]
TWT48U = [{'Code': '00939', 'Date': '1160104', 'CashDividend': '0.150000'},
          {'Code': '0056', 'Date': '1160122', 'CashDividend': ''},          # amount not announced yet
          {'Code': '2330', 'Date': '1160115', 'CashDividend': '5.0'}]       # not an ETF
PREPOST = [{'SecuritiesCompanyCode': '00950B', 'ExRrightsExDividendDate': '1160104', 'CashDividend': '0.06500000'}]


def finmind_rows(code, cash):
    return [{'stock_id': code, 'CashExDividendTradingDate': '2027-01-04', 'CashDividendPaymentDate': '2027-01-20',
             'CashEarningsDistribution': cash, 'CashStatutorySurplus': 0},
            {'stock_id': code, 'CashExDividendTradingDate': '2026-10-02', 'CashDividendPaymentDate': '2026-10-20',
             'CashEarningsDistribution': 0.1, 'CashStatutorySurplus': 0}]


def lists(url, max_bytes):
    return {job.LISTED: LISTED, job.OTC: OTC, job.OFFICIAL_FEEDS[0][1]: TWT48U,
            job.OFFICIAL_FEEDS[1][1]: PREPOST, job.OFFICIAL_FEEDS[2][1]: []}[url]


def run(**kw):
    init_db()
    base = dict(now=1e9, today=TODAY, lists=lists, budget=BUDGET, used=lambda: (0, 0, 0), slot=lambda: True,
                finmind=lambda s, t, d: finmind_rows(s.split('.')[0], 0.15 if s == '00939.TW' else 0.065))
    base.update(kw)
    return job.run('token', **base)


def test_universe_uses_both_exchanges_and_skips_foreign_currency_lines():
    symbols = job.universe_from(LISTED, OTC)
    assert '00939.TW' in symbols and '00950B.TWO' in symbols
    assert '00636K.TW' not in symbols and '00687C.TWO' not in symbols and '6488.TWO' not in symbols


def test_official_tables_keep_only_announced_etf_amounts_and_accumulate():
    rows = job.official_rows('TW', TWT48U, 'Code', 'Date', 1.0)
    assert rows == {'TW|00939|2027-01-04': {'cash': 0.15, 'seen': 1.0}}
    merged = job.merge_official({'TW|00878|2026-05-01': {'cash': 0.5, 'seen': 0}, **rows},
                                {'TW|00939|2027-01-04': {'cash': 0.15, 'seen': 9.0}}, TODAY)
    assert merged == {'TW|00939|2027-01-04': {'cash': 0.15, 'seen': 1.0}}   # old ex-date dropped, seen kept


def test_room_never_takes_defensive_or_foreground_share():
    assert job.room(0, 0, 0, BUDGET) == 60
    assert job.room(100, 0, 0, BUDGET) == 20          # 300 - 60 - 120 - 100
    assert job.room(100, 120, 0, BUDGET) == 60        # defensive used its share already
    assert job.room(0, 0, 55, BUDGET) == 5
    assert job.room(250, 120, 0, BUDGET) == 0


def test_run_fetches_oldest_first_within_the_budget_and_writes_only_shadow_documents():
    result = run(used=lambda: (220, 0, 0))   # room 0: nothing fetched
    assert result['fetched'] == 0 and result['universe'] == 222
    result = run(used=lambda: (0, 0, 0))
    assert result['fetched'] == 60 and result['errors'] == {}
    first = set(s for s in get(job.STATE)['at'] if get(job.SHADOW + s))
    result = run(now=1e9 + 10)
    second = {s for s, t in get(job.STATE)['at'].items() if t == 1e9 + 10}
    assert len(second) == 60 and not (second & first)   # the next 60, not the same ones
    doc = get(job.SHADOW + sorted(first)[0])
    assert doc['source'] == 'FinMind / TaiwanStockDividend' and doc['official'] is False
    assert doc['paid_365d_per_unit'] is not None
    assert get('annual:shared:' + sorted(first)[0]) is None   # nothing scores from it


def test_audit_compares_only_after_the_announcement_and_needs_both_markets():
    official = {'TW|00939|2027-01-04': {'cash': 0.15, 'seen': 5}, 'TWO|00950B|2027-01-04': {'cash': 0.065, 'seen': 5}}
    shadows = {'00939.TW': {'at': 9, 'rows': [{'ex': '2027-01-04', 'cash': 0.15}]},
               '00950B.TWO': {'at': 4, 'rows': [{'ex': '2027-01-04', 'cash': 0.065}]}}   # fetched before: skipped
    out = job.audit(official, shadows)
    assert out['compared'] == 1 and out['verdict'] == 'insufficient'
    many = {f'{s}|00{n}|2027-01-04': {'cash': 0.1, 'seen': 1} for n in range(900, 905) for s in ('TW', 'TWO')}
    shadows = {f'00{n}.{s}': {'at': 2, 'rows': [{'ex': '2027-01-04', 'cash': 0.1}]} for n in range(900, 905)
               for s in ('TW', 'TWO')}
    assert job.audit(many, shadows)['verdict'] == 'pass'
    shadows['00900.TW']['rows'][0]['cash'] = 0.2
    shadows['00901.TW']['rows'][0]['cash'] = 0.2
    out = job.audit(many, shadows)
    assert out['verdict'] == 'fail' and out['disagree'] == ['00900.TW', '00901.TW']


def test_run_end_to_end_audit_and_finmind_refusal_stops_the_pass():
    put(job.STATE, {})
    put(job.OFFICIAL, {})
    run(budget=SimpleNamespace(DAILY=300, DEFENSIVE=0, FOREGROUND=0, ETF_DIVIDENDS=300))   # all 222 in one pass
    audit = get(job.AUDIT)
    assert audit['compared'] == 2 and audit['agree'] == 2 and audit['markets'] == ['TW', 'TWO']

    def refused(symbol, token, today):
        raise PermissionError('http_402')
    result = run(now=2e9, finmind=refused)
    assert result['fetched'] == 0 and result['errors'] == {'finmind': 'http_402'}


def test_audit_counts_missing_and_conflicting_distributions_against_the_pass():
    many = {f'{s}|00{n}|2027-01-04': {'cash': 0.1, 'seen': 1} for n in range(900, 905) for s in ('TW', 'TWO')}
    shadows = {f'00{n}.{s}': {'at': 2, 'rows': [{'ex': '2027-01-04', 'cash': 0.1}]} for n in range(900, 905)
               for s in ('TW', 'TWO')}
    many.update({f'TW|00{n}|2027-01-04': {'cash': 0.1, 'seen': 1} for n in range(910, 915)})
    shadows.update({f'00{n}.TW': {'at': 2, 'rows': []} for n in range(910, 915)})   # FinMind lacks them
    out = job.audit(many, shadows)
    assert out['compared'] == 10 and len(out['not_in_finmind']) == 5 and out['verdict'] == 'fail'
    conflict = {f'00{n}.{s}': {'at': 2, 'rows': [{'ex': '2027-01-04', 'cash': 0.1}, {'ex': '2027-01-04', 'cash': 0.3}]}
                for n in range(900, 905) for s in ('TW', 'TWO')}
    only = {k: v for k, v in many.items() if k.split('|')[1] < '00910'}
    assert job.audit(only, conflict)['agree'] == 0


def test_reservation_enforces_the_protected_ceiling_even_if_others_spend_meanwhile(monkeypatch):
    from app.db import reserve_budget
    from app.services import finmind_budget
    init_db()
    day = str(TODAY)
    for _ in range(100):
        reserve_budget('finmind:' + day, 300)   # others used 100 before the run
    monkeypatch.setattr(finmind_budget, 'hourly_slot', lambda: True)
    ceiling = 300 - 60 - 120
    taken = 0
    for _ in range(30):
        if job._slot(TODAY, BUDGET, ceiling):
            taken += 1
        reserve_budget('finmind:' + day, 300)   # another job spends one meanwhile
    assert taken < 20 and taken > 0


def test_near_but_different_duplicates_are_a_conflict_and_identical_ones_are_not():
    official = {f'{s}|00{n}|2027-01-04': {'cash': 0.15, 'seen': 1} for n in range(900, 905) for s in ('TW', 'TWO')}
    near = {f'00{n}.{s}': {'at': 2, 'rows': [{'ex': '2027-01-04', 'cash': 0.1496}, {'ex': '2027-01-04', 'cash': 0.1504}]}
            for n in range(900, 905) for s in ('TW', 'TWO')}
    assert job.audit(official, near)['agree'] == 0
    same = {k: {'at': 2, 'rows': [{'ex': '2027-01-04', 'cash': 0.15}] * 2} for k in near}
    assert job.audit(official, same)['verdict'] == 'pass'
