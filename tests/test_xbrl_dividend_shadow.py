"""Cash dividends paid from the XBRL archive: kept as their own snapshot and compared with
mopsfin (cashflow:official) before anything may read them."""
from jobs import refresh_mops_bulk as job


class DB(dict):
    def as_db(self):
        return {'get': lambda k, d=None: self.get(k, d),
                'get_many': lambda keys: {k: self[k] for k in keys if k in self},
                'put': self.__setitem__, 'put_many': self.update}


def dividends(n, paid=1_000_000, concept='DividendsPaidClassifiedAsFinancingActivities'):
    return {f'{1000 + i}': {'paid': paid, 'signed': -paid, 'concept': concept, 'context': 'c',
                            'filing': 'f', 'industry': 'x'} for i in range(n)}


def allowed(n):
    return {f'{1000 + i}.TW' for i in range(n)}


def mopsfin(store, code, value, year=2025):
    store[f'cashflow:official:{code}.TW'] = {'rows': {str(year): {'cash_dividends_paid': value, 'currency': 'TWD'}}}


def test_stored_apart_and_audited_by_concept():
    store = DB()
    data = dividends(250)
    data['1249'] = {**data['1249'], 'concept': 'DividendsPaidClassifiedAsOperatingActivities'}
    for i in range(30):
        mopsfin(store, 1000 + i, 1_000_000 + 900)      # inside 1,000 TWD rounding
    mopsfin(store, 1030, 2_000_000)                     # disagrees
    mopsfin(store, 1031, 0)                             # zero against a payment
    out = job.shadow_dividends(2025, data, allowed(250), store.as_db(), now=1.0, today='2026-12-23')
    assert out['status'] == 'stored' and out['codes'] == 250
    assert out['compared'] == 32 and out['agree'] == 30
    assert out['by_concept']['financing'] == {'compared': 32, 'agree': 30, 'zero_mismatch': 1, 'disagree': 1}
    assert out['verdict'] == 'fail'                    # 30/32 < 95%
    assert store[job.DIVIDEND_KEY.format(year=2025)]['data'] == data
    assert store[job.DIVIDEND_AUDIT_KEY.format(year=2025)]['verdict'] == 'fail'
    assert not any(k.startswith('financial:official:') for k in store)


def test_pass_needs_thirty_comparisons():
    store = DB()
    for i in range(29):
        mopsfin(store, 1000 + i, 1_000_000)
    out = job.shadow_dividends(2025, dividends(250), allowed(250), store.as_db(), 1.0, '2026-12-23')
    assert out['verdict'] == 'insufficient'
    mopsfin(store, 1029, 1_005_000)                     # 0.5%: agrees
    out = job.shadow_dividends(2025, dividends(250), allowed(250), store.as_db(), 1.0, '2026-12-23')
    assert (out['verdict'], out['compared'], out['agree']) == ('pass', 30, 30)


def test_a_smaller_archive_never_replaces_the_accepted_snapshot():
    store = DB()
    job.shadow_dividends(2025, dividends(300), allowed(300), store.as_db(), 1.0, '2026-12-23')
    out = job.shadow_dividends(2025, dividends(230), allowed(300), store.as_db(), 2.0, '2026-12-24')
    assert out == {'status': 'shrank', 'codes': 230, 'previous': 300}
    assert len(store[job.DIVIDEND_KEY.format(year=2025)]['data']) == 300
    assert job.shadow_dividends(2025, dividends(150), allowed(300), store.as_db(), 3.0, 'x')['status'] == 'too_few'
    assert job.shadow_dividends(2025, None, allowed(300), store.as_db(), 3.0, 'x') == {'status': 'no_dividends'}


def test_dry_run_universe_is_never_audited():
    out = job.audit_dividends(2025, dividends(5), job._AllCodes(), DB().as_db())
    assert out == {'verdict': 'insufficient', 'compared': 0}


def test_every_concept_must_agree_not_only_the_pooled_share():
    store = DB()
    data = dividends(250)
    for i in range(190):
        mopsfin(store, 1000 + i, 1_000_000)
    for i in range(190, 200):
        data[str(1000 + i)] = {**data[str(1000 + i)], 'concept': 'DividendsPaidClassifiedAsOperatingActivities'}
        mopsfin(store, 1000 + i, 1_000_000 if i < 199 else 3_000_000)
    out = job.shadow_dividends(2025, data, allowed(250), store.as_db(), 1.0, 'x')
    assert out['agree'] == 199 and out['compared'] == 200          # pooled 99.5%
    assert out['by_concept']['operating']['agree'] == 9
    assert out['verdict'] == 'fail'


def test_a_shadow_failure_never_stops_the_refresh(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError('db down')
    monkeypatch.setattr(job, 'audit_dividends', boom)
    store = DB()
    try:
        job.shadow_dividends(2025, dividends(250), allowed(250), store.as_db(), 1.0, 'x')
    except RuntimeError:
        pass
    assert job.DIVIDEND_KEY.format(year=2025) not in store     # nothing half-written
