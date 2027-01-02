"""XBRL basic EPS as the referee when the two MOPS summary pages disagree."""
from datetime import date

from app.providers import mops_xbrl as mx
from jobs import refresh_mops_bulk as job
from tests.test_fcf_yield_bulk import OCF, PPE, archive, fact, report
from tests.test_mops_bulk import FakeDB

PER_SHARE = ('<xbrli:unit id="TWD_per_share"><xbrli:divide><xbrli:unitNumerator><xbrli:measure>iso4217:TWD'
             '</xbrli:measure></xbrli:unitNumerator><xbrli:unitDenominator><xbrli:measure>xbrli:shares'
             '</xbrli:measure></xbrli:unitDenominator></xbrli:divide></xbrli:unit>')


def eps_fact(value, sign=None, cid='From20250101To20251231', unit='TWD_per_share'):
    return fact(mx.EPS, value, cid=cid, sign=sign, unit=unit, scale='0')


def eps_report(code='7780', facts=()):
    html = report(code, facts=[fact(OCF, '10', sign=None), fact(PPE, '4'), *facts])
    return html.replace('</ix:resources>', PER_SHARE + '</ix:resources>')


def test_full_year_basic_eps_is_read_with_its_sign():
    assert mx.parse_report(eps_report(facts=[eps_fact('5.06')]), 2025, '7780')['eps'] == 5.06
    assert mx.parse_report(eps_report(facts=[eps_fact('0.50', sign='-')]), 2025, '7780')['eps'] == -0.5


def test_eps_needs_the_full_year_context_and_a_per_share_unit():
    prior = eps_fact('9.99', cid='From20240101To20241231')
    assert 'eps' not in mx.parse_report(eps_report(facts=[prior]), 2025, '7780')
    assert 'eps' not in mx.parse_report(eps_report(facts=[eps_fact('5.06', unit='TWD')]), 2025, '7780')


def test_conflicting_eps_is_rejected_not_guessed():
    out = mx.parse_report(eps_report(facts=[eps_fact('5.06'), eps_fact('0.51')]), 2025, '7780')
    assert 'eps' not in out and out['eps_rejected'] == 'unreadable_or_conflicting'


def test_archive_returns_eps_even_without_a_cash_flow_pair(tmp_path):
    members = {
        'tifrs-fr1-m1-ci-cr-7780-2025Q4.html': eps_report(facts=[eps_fact('5.06')]),
        'tifrs-fr1-m1-ci-cr-3338-2025Q4.html': report('3338', facts=[eps_fact('1.08')]).replace(
            '</ix:resources>', PER_SHARE + '</ix:resources>'),
    }
    pairs, stats, eps = mx.parse_archive(archive(tmp_path, members), 2025, with_eps=True)
    assert set(pairs) == {'7780'}
    assert eps == {'7780': {'eps': 5.06, 'scope': 'cr', 'filing': 'tifrs-fr1-m1-ci-cr-7780-2025Q4.html'},
                   '3338': {'eps': 1.08, 'scope': 'cr', 'filing': 'tifrs-fr1-m1-ci-cr-3338-2025Q4.html'}}
    assert stats['eps'] == 2 and stats['eps_rejected'] == 0


def test_adjudication_names_the_page_the_annual_report_agrees_with():
    store = FakeDB()
    store['mops_bulk:xbrl_eps:2025'] = {'schema': 1, 'as_of': '2026-12-31', 'data': {
        '7780': {'eps': 5.06}, '3338': {'eps': 1.08}, '6207': {'eps': 1.5}, '1234': {'eps': 2.0}}}
    disputes = {('sii', 2025): {'7780': (0.51, 5.06), '3338': (1.8, 1.08), '6207': (0.9, 2.02),
                                '6264': (-0.5, 0.5)},
                ('otc', 2025): {'1234': (2.0, 2.01)}, ('sii', 2024): {}}
    assert job.adjudicate_eps(disputes, store.db()) == {
        'otc:2025': {'both': ['1234'], 'xbrl_as_of': '2026-12-31'},
        'sii:2025': {'ratio': ['3338', '7780'], 'neither': ['6207'], 'no_xbrl': ['6264'], 'xbrl_as_of': '2026-12-31'}}
    # This run's archive refresh was rejected: the older snapshot gives no verdict.
    assert job.adjudicate_eps({('sii', 2025): {'7780': (0.51, 5.06)}}, store.db(), {2025}) == {
        'sii:2025': {'xbrl_refresh_rejected': ['7780']}}


def test_no_stored_snapshot_means_no_verdict_rather_than_a_guess():
    out = job.adjudicate_eps({('sii', 2025): {'7780': (0.51, 5.06)}}, FakeDB().db())
    assert out == {'sii:2025': {'no_xbrl': ['7780']}}


def test_eps_snapshot_has_the_same_size_guards_as_dividends():
    store = FakeDB()
    db = store.db()
    small = {f'{c}': {'eps': 1.0} for c in range(10)}
    assert job.store_xbrl_eps(2025, small, db, 1, date(2026, 12, 31)) == {'status': 'too_few', 'codes': 10}
    full = {f'{c}': {'eps': 1.0} for c in range(1000, 1300)}
    assert job.store_xbrl_eps(2025, full, db, 1, date(2026, 12, 31))['status'] == 'stored'
    shrunk = {f'{c}': {'eps': 1.0} for c in range(1000, 1230)}
    assert job.store_xbrl_eps(2025, shrunk, db, 2, date(2026, 12, 31))['status'] == 'shrank'
    assert len(store['mops_bulk:xbrl_eps:2025']['data']) == 300
    assert job.store_xbrl_eps(2025, None, db, 3, date(2026, 12, 31)) == {'status': 'no_eps'}


def test_run_stores_the_eps_referee_and_reports_a_verdict_per_disputed_company():
    store = FakeDB()
    snap = lambda d: {'schema': job.SCHEMA, 'at': 1e9, 'as_of': '2026-12-01', 'data': d}
    store[job.SNAPSHOT_KEY.format(report='t163sb04', market='otc', year=2025)] = snap(
        {'7780': {'eps': 0.51, 'revenue_thousand': 10.0}, '6264': {'eps': -0.5, 'revenue_thousand': 10.0}})
    store[job.SNAPSHOT_KEY.format(report='t51sb02', market='otc', year=2025)] = snap(
        {'7780': {'eps': 5.06, 'roe_pct': 5.0}, '6264': {'eps': 0.5, 'roe_pct': 5.0}})
    codes = [f'{c}' for c in range(1000, 1300)] + ['7780']

    def fetch_xbrl(year):
        pairs = {c: {'ocf': 10, 'capex': 4, 'context': f'From{year}0101To{year}1231', 'scope': 'cr',
                     'filing': f'tifrs-fr1-m1-ci-cr-{c}-{year}Q4.html', 'industry': 'ci'} for c in codes}
        return {'pairs': pairs, 'stats': {'pairs': len(pairs)}, 'dividends': {},
                'eps': {c: {'eps': 5.06 if c == '7780' else 1.0, 'scope': 'cr', 'filing': 'f'} for c in codes}}
    result = job.run(db=store.db(), fetch=lambda *a: '', fetch_xbrl=fetch_xbrl,
                     fetch_close=lambda market, day: None, today=date(2026, 12, 31), now=2e9,
                     allowed={f'{c}.TWO' for c in codes} | {'6264.TWO'}, sleep=lambda s: None,
                     max_requests=500, seconds=100000)
    assert result['xbrl_eps']['2025'] == {'status': 'stored', 'codes': 301}
    assert 'eps' not in store['mops_bulk:snap:tifrs:all:2025']['data']
    assert result['eps_disputed'] == {'otc:2025': ['6264', '7780']}
    assert result['eps_adjudication'] == {'otc:2025': {'ratio': ['7780'], 'no_xbrl': ['6264'], 'xbrl_as_of': '2026-12-31'}}
    # A later run whose archive shrank keeps the old snapshot but gives no verdict from it.
    codes[:] = codes[:200]
    state = store['mops_bulk:state']
    state.pop('tifrs|all|2025')   # due again
    again = job.run(db=store.db(), fetch=lambda *a: '', fetch_xbrl=fetch_xbrl,
                    fetch_close=lambda market, day: None, today=date(2026, 12, 31), now=2e9 + 90000,
                    allowed={f'{c}.TWO' for c in range(1000, 1300)} | {'7780.TWO', '6264.TWO'},
                    sleep=lambda s: None, max_requests=500, seconds=100000)
    assert again['eps_adjudication']['otc:2025'] == {'xbrl_refresh_rejected': ['6264', '7780']}
