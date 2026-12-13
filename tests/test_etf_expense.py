"""ETF 年度總費用率：投信投顧公會全年費用比率 → 上市ETF代號 → 規則評等。"""
import pytest

from app.db import get, put
from app.providers import sitca_expense
from app.providers.fundamentals import EXPENSE_KEY, attach_expense
from app.services.freshness import local_now


def _select(name, options, chosen):
    selected = 'selected="selected" '
    opts = ''.join(f'<option {selected if v == chosen else ""}value="{v}">{v}</option>' for v in options)
    return f'<select name="ctl00$ContentPlaceHolder1${name}" id="x">{opts}</select>'


ROW = ('<tr><td>AH11</td><td>{tax}</td><td>{name}</td>'
       + '<td>1</td><td>0.01%</td><td>1</td><td>0.02%</td><td>0</td><td>0.00%</td>'
       + '<td>1</td><td>0.11%</td><td>1</td><td>0.03%</td><td>0</td><td>0.00%</td><td>1</td><td>0.05%</td>'
       + '<td>9</td><td>{pct}%</td></tr>')


def page(year='2025', period='Year', months=('Year', '0331', '1', '12'), rows=None):
    rows = rows if rows is not None else [ROW.format(tax=f'{i:08d}', name=f'F{i}', pct='0.30') for i in range(400)]
    header = ('<tr><th>類型代號</th><th>基金統編</th><th>基金名稱</th><th>交易直接成本</th>'
              '<th>會計帳列之費用</th><th>合計( = A + B )</th></tr>')
    return ('<input type="hidden" name="__VIEWSTATE" id="__VIEWSTATE" value="v" />'
            + _select('ddlQ_Y', ['2024', '2025', '2026'], year) + _select('ddlQ_M', list(months), period)
            + '<table><tr><td>x</td></tr></table><table>' + header + ''.join(rows) + '</table>')


def test_parse_reads_full_year_total_and_components():
    rows = [ROW.format(tax='98764389', name='元大台灣卓越50基金', pct='0.22')]
    rows += [ROW.format(tax=f'{i:08d}', name='F', pct='1.00') for i in range(400)]
    parsed = sitca_expense.parse(page(rows=rows))
    assert parsed['98764389']['pct'] == 0.22
    assert parsed['98764389']['direct_pct'] == 0.03          # 0.01 + 0.02 - 0.00
    assert parsed['98764389']['accounting_pct'] == 0.19      # 0.11 + 0.03 + 0 + 0.05


def test_parse_rejects_changed_header_too_few_rows_and_drops_duplicate_ids():
    with pytest.raises(sitca_expense.ContractError):
        sitca_expense.parse(page().replace('合計( = A + B )', '總計'))
    with pytest.raises(sitca_expense.ContractError):
        sitca_expense.parse(page(rows=[ROW.format(tax='12345678', name='F', pct='0.3')]))
    rows = [ROW.format(tax='11111111', name='A', pct='0.3'), ROW.format(tax='11111111', name='B', pct='0.9')]
    rows += [ROW.format(tax=f'{i:08d}', name='F', pct='1.00') for i in range(400)]
    assert '11111111' not in sitca_expense.parse(page(rows=rows))


class FakeSession:
    def __init__(self, pages):
        self.pages = list(pages); self.posts = []; self.headers = {}

    def request(self, method, url, data=None, **kw):
        self.posts.append((method, data))
        body = self.pages.pop(0).encode()

        class R:
            status_code = 200; encoding = 'utf-8'
            def raise_for_status(self): pass
            def iter_content(self, n): yield body
            def __enter__(self): return self
            def __exit__(self, *a): return False
        return R()


def test_fetch_selects_year_first_then_full_year():
    s = FakeSession([page('2026', '10'), page('2025', '1'), page('2025', 'Year')])
    sitca_expense.fetch_page(2025, session=s)
    assert [m for m, _ in s.posts] == ['GET', 'POST', 'POST']
    assert s.posts[2][1]['ctl00$ContentPlaceHolder1$ddlQ_M'] == 'Year'


def test_fetch_rejects_month_data_returned_as_full_year():
    # The server resets the period to December when the year changes in the same post.
    s = FakeSession([page('2026', '10'), page('2025', '1'), page('2025', '12')])
    with pytest.raises(sitca_expense.ContractError):
        sitca_expense.fetch_page(2025, session=s)


def test_fetch_rejects_final_page_without_december():
    s = FakeSession([page('2026', '10'), page('2025', '1'), page('2025', 'Year', months=('Year', '1', '10'))])
    with pytest.raises(sitca_expense.ContractError, match='12月'):
        sitca_expense.fetch_page(2025, session=s)


def test_fetch_rejects_first_post_not_switching_year():
    s = FakeSession([page('2026', '10'), page('2024', '1'), page('2025', 'Year')])
    with pytest.raises(sitca_expense.ContractError, match='指定年度'):
        sitca_expense.fetch_page(2025, session=s)


def test_percent_with_comma_decimal_is_not_read_as_whole_percent():
    assert sitca_expense._pct('0,49%') is None and sitca_expense._pct('0.49%') == 0.49


def test_fetch_rejects_year_in_progress():
    s = FakeSession([page('2026', '10'), page('2026', '1', months=('Year', '1', '10'))])
    with pytest.raises(sitca_expense.ContractError, match='12月'):
        sitca_expense.fetch_page(2026, session=s)


def fund(code, tax, established='1010101'):
    return {'基金代號': code, '基金統一編號': tax, '成立日期': established}


def test_map_funds_keeps_only_funds_open_for_the_whole_year():
    from jobs.refresh_etf_expense import map_funds
    sitca = {'98764389': {'pct': 0.22, 'name': '元大台灣卓越50基金'},
             '22222222': {'pct': 0.10, 'name': '新基金'},
             '33333333': {'pct': 0.40, 'name': '重複'}}
    records = [fund('0050', '98764389', '0920625'), fund('00999', '22222222', '1140301'),
               fund('00888', '44444444'), fund('00777', '33333333'), fund('00776', '33333333')]
    records += [fund('00555', '98764389'.replace('9', '8')), fund('00555', '55555555')]   # one code, two ids
    records += [fund('00636', '42260528'), {**fund('00636K', '42260528'), '基金類型': '國外成份/加掛外幣證券指數股票型基金'}]
    sitca['42260528'] = {'pct': 0.6, 'name': '國泰中國A50'}
    rows, excluded = map_funds(records, sitca, 2025)
    assert set(rows) == {'0050', '00636', '00636K'} and rows['0050']['pct'] == 0.22
    assert rows['00636K']['pct'] == rows['00636']['pct'] == 0.6
    assert excluded == {'00999': 'new_fund', '00888': 'not_in_sitca', '00777': 'ambiguous',
                        '00776': 'ambiguous', '00555': 'ambiguous'}


def _sitca(n):
    return {f'{i:08d}': {'pct': 0.3, 'name': 'F'} for i in range(n)}


def _funds(n):
    return {'records': [fund(f'00{i:03d}', f'{i:08d}') for i in range(n)], 'complete': True}


def test_job_stores_mapping_and_keeps_data_on_failure(monkeypatch):
    import requests
    from jobs import refresh_etf_expense as job
    year = local_now().date().year - 1
    monkeypatch.setattr(job, 'fetch_year', lambda y, **k: _sitca(60) if y == year else (_ for _ in ()).throw(AssertionError))
    monkeypatch.setattr(job, 'fetch_json', lambda *a, **k: _funds(60))
    assert job.run(now=1000)['status'] == 'ok'
    doc = get(EXPENSE_KEY)
    assert doc['year'] == year and doc['count'] == 60 and doc['rows']['00001']['pct'] == 0.3
    # Within the weekly window nothing is fetched again.
    assert job.run(now=2000)['status'] == 'cached'

    def down(y, **k): raise requests.ConnectionError()
    monkeypatch.setattr(job, 'fetch_year', down)
    put(job.STATE, {})
    assert job.run(now=1000 + 8 * 86400)['status'] == 'failed'
    assert get(EXPENSE_KEY)['count'] == 60


def test_same_year_shrink_keeps_previous_mapping(monkeypatch):
    from jobs import refresh_etf_expense as job
    monkeypatch.setattr(job, 'fetch_json', lambda *a, **k: _funds(100))
    monkeypatch.setattr(job, 'fetch_year', lambda y, **k: _sitca(100))
    assert job.run(now=1000)['count'] == 100
    monkeypatch.setattr(job, 'fetch_year', lambda y, **k: _sitca(79))   # below 80% of 100
    put(job.STATE, {})
    result = job.run(now=1000 + 8 * 86400)
    assert result['status'] == 'failed' and '100' in result['errors'][0]
    assert get(EXPENSE_KEY)['count'] == 100
    monkeypatch.setattr(job, 'fetch_year', lambda y, **k: _sitca(80))   # within the limit
    put(job.STATE, {})
    assert job.run(now=1000 + 16 * 86400)['count'] == 80


def test_job_falls_back_to_previous_year_before_december_is_published(monkeypatch):
    from jobs import refresh_etf_expense as job
    this = local_now().date().year
    calls = []

    def fetch(y, **k):
        calls.append(y)
        if y == this - 1:
            raise job.NotPublished('公會此年度尚未公布12月，全年資料未齊')
        return _sitca(60)
    monkeypatch.setattr(job, 'fetch_year', fetch)
    monkeypatch.setattr(job, 'fetch_json', lambda *a, **k: _funds(60))
    result = job.run(now=1000)
    assert result['year'] == this - 2 and calls == [this - 1, this - 2]
    assert result['status'] == 'ok' and '12月' in result['errors'][0]


def test_format_change_does_not_fall_back_to_older_year(monkeypatch):
    from jobs import refresh_etf_expense as job
    calls = []

    def fetch(y, **k):
        calls.append(y)
        raise job.ContractError('公會費用比率表欄位已變更')
    monkeypatch.setattr(job, 'fetch_year', fetch)
    result = job.run(now=1000)
    assert result['status'] == 'failed' and len(calls) == 1


def test_conflicting_row_with_bad_date_still_blocks_mapping():
    from jobs.refresh_etf_expense import map_funds
    sitca = {'11111111': {'pct': 0.2, 'name': 'A'}, '22222222': {'pct': 0.9, 'name': 'B'}}
    rows, excluded = map_funds([fund('0050', '11111111'), fund('0050', '22222222', '')], sitca, 2025)
    assert rows == {} and excluded == {'0050': 'ambiguous'}
    # A fund founded after the year started is new, even when the association has no row for it yet.
    rows, excluded = map_funds([fund('00999', '33333333', '1140301')], sitca, 2025)
    assert excluded == {'00999': 'new_fund'}


def test_expense_threshold_equality_is_not_passed_by_float_noise():
    from app.services.multifactor import DEFAULT, evaluate
    import copy
    c = copy.deepcopy(DEFAULT)
    for r in c['etf_rules']:
        if r['metric'] == 'expense_pct':
            r['threshold'] = 0.41
    data = {'symbol': '0050.TW', 'kind': 'ETF', 'expense_ratio': 0.41 / 100,
            'expense_ratio_basis': 'annual_total_expense', 'data_status': 'ok'}
    rating = evaluate(data, c, {}, local_now().date(), market_check=lambda d, t: True)
    check = next(x for x in rating['checks'] if x['metric'] == 'expense_pct')
    assert check['value'] == 0.41 and check['passed'] is False


def test_uncovered_etf_reasons_distinguish_new_funds():
    from app.services.data_quality import report
    year = local_now().date().year - 1
    doc = {'year': year, 'rows': {'0050': {'pct': 0.22}}, 'excluded': {'00999': 'new_fund', '00635U': 'not_in_sitca'}}
    read = lambda k, d=None: doc if k == EXPENSE_KEY else d
    rating = {'checks': [{'metric': 'expense_pct', 'label': 'x', 'passed': None, 'required': True, 'years': 1}]}
    new = report({'symbol': '00999.TW', 'kind': 'ETF'}, {}, rating, read)['rule_fields'][0]
    futures = report({'symbol': '00635U.TW', 'kind': 'ETF'}, {}, rating, read)['rule_fields'][0]
    assert new['state'] == 'missing' and '完整年度' in new['reason']
    assert futures['state'] == 'unsupported' and '未收錄' in futures['reason']


def test_cli_exits_nonzero_on_failure(monkeypatch, tmp_path):
    from jobs import refresh_etf_expense as job
    summary = tmp_path / 'summary.md'
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    monkeypatch.setattr(job, 'fetch_year', lambda *a, **k: (_ for _ in ()).throw(job.ContractError('公會費用比率表欄位已變更')))
    with pytest.raises(SystemExit) as exit_info:
        job.main()
    assert exit_info.value.code == 1
    assert '公會費用比率表欄位已變更' in summary.read_text(encoding='utf-8')


def test_attach_uses_recent_full_year_only():
    today = local_now().date()
    doc = {'year': today.year - 1, 'source_url': sitca_expense.URL, 'basis': 'b',
           'rows': {'0050': {'pct': 0.22, 'tax_id': '98764389'}}}
    read = lambda k, d=None: doc if k == EXPENSE_KEY else d
    data = {'kind': 'ETF'}
    attach_expense(data, read, 'TW', '0050', today)
    assert data['expense_ratio'] == pytest.approx(0.0022)
    assert data['expense_ratio_basis'] == 'annual_total_expense'
    assert data['expense_ratio_details']['year'] == today.year - 1
    for stale_year in (today.year - 3, today.year):
        old = {**doc, 'year': stale_year}
        data = {'kind': 'ETF', 'expense_ratio': 0.001, 'expense_ratio_basis': 'annual_total_expense'}
        attach_expense(data, lambda k, d=None: old, 'TW', '0050', today)
        assert 'expense_ratio' not in data and 'expense_ratio_basis' not in data
    data = {'kind': 'ETF'}
    attach_expense(data, read, 'TWO', '0050', today)
    assert 'expense_ratio' not in data


def test_etf_rating_no_longer_blocked_by_expense_ratio():
    from app.services.multifactor import DEFAULT, evaluate
    today = local_now().date()
    data = {'symbol': '0050.TW', 'kind': 'ETF', 'expense_ratio': 0.0022,
            'expense_ratio_basis': 'annual_total_expense', 'yield': 3.5, 'yield_basis': 'trailing_paid_365d',
            'data_status': 'ok'}
    rating = evaluate(data, DEFAULT, {}, today, market_check=lambda d, t: True)
    check = next(c for c in rating['checks'] if c['metric'] == 'expense_pct')
    assert check['value'] == pytest.approx(0.22) and check['passed'] is True
    high = evaluate({**data, 'expense_ratio': 0.0057}, DEFAULT, {}, today, market_check=lambda d, t: True)
    check = next(c for c in high['checks'] if c['metric'] == 'expense_pct')
    assert check['passed'] is False


def test_fundamentals_attach_sets_expense_for_listed_etf():
    from app.providers.fundamentals import attach
    today = local_now().date()
    docs = {'fundamentals:index:TW': {'0050': {'name': '元大台灣50', 'fields': {
                'kind': {'value': 'ETF', 'as_of': str(today), 'source': 's'}}}},
            EXPENSE_KEY: {'year': today.year - 1, 'rows': {'0050': {'pct': 0.22}}}}
    data = attach({'symbol': '0050.TW', 'expense_ratio': None}, docs)
    assert data['expense_ratio'] == pytest.approx(0.0022)
    assert not any('年度總費用率' in w for w in data['warnings'])


def test_rating_keys_include_expense_document():
    from app.services.multifactor import _rating_keys
    from app.db import market_wide_keys
    assert EXPENSE_KEY in _rating_keys([{'symbol': '0050.TW'}], 'public')
    assert EXPENSE_KEY not in _rating_keys([{'symbol': '6488.TWO'}], 'public')
    assert EXPENSE_KEY in market_wide_keys()


@pytest.mark.parametrize('first', ['<html>maintenance</html>',
                                   '<input type="hidden" name="__VIEWSTATE" id="__VIEWSTATE" value="v" />'
                                   '<select name="ctl00$ContentPlaceHolder1$ddlQ_Y" id="x"></select>'])
def test_broken_page_is_a_format_error_not_unpublished(first):
    s = FakeSession([first])
    with pytest.raises(sitca_expense.ContractError) as info:
        sitca_expense.fetch_page(2025, session=s)
    assert not isinstance(info.value, sitca_expense.NotPublished)


def test_fallback_to_cached_year_keeps_note(monkeypatch):
    from jobs import refresh_etf_expense as job
    this = local_now().date().year
    put(EXPENSE_KEY, {'year': this - 2, 'fetched_at': 1000, 'rows': {}})
    monkeypatch.setattr(job, 'fetch_year', lambda y, **k: (_ for _ in ()).throw(job.NotPublished('公會此年度尚未公布12月，全年資料未齊')))
    result = job.run(now=2000)
    assert result['status'] == 'cached' and result['year'] == this - 2 and '12月' in result['errors'][0]


def test_option_without_value_is_a_format_error():
    broken = page('2026', '10').replace('<option value="2025">2025</option>', '<option>2025</option>')
    assert '<option>2025</option>' in broken
    with pytest.raises(sitca_expense.ContractError) as info:
        sitca_expense.fetch_page(2025, session=FakeSession([broken]))
    assert not isinstance(info.value, sitca_expense.NotPublished)


def test_data_value_attribute_is_not_a_value():
    broken = page('2025', 'Year').replace('<option value="12">', '<option data-value="12">')
    s = FakeSession([page('2026', '10'), page('2025', '1'), broken])
    with pytest.raises(sitca_expense.ContractError) as info:
        sitca_expense.fetch_page(2025, session=s)
    assert not isinstance(info.value, sitca_expense.NotPublished)


def test_duplicate_named_menu_is_a_format_error():
    final = page('2025', 'Year', months=('Year', '1')) + _select('ddlQ_M', ['12'], '')
    s = FakeSession([page('2026', '10'), page('2025', '1'), final])
    with pytest.raises(sitca_expense.ContractError, match='重複'):
        sitca_expense.fetch_page(2025, session=s)


@pytest.mark.parametrize('months', [(), ('Year',)])
def test_period_menu_missing_or_without_months_is_a_format_error(months):
    s = FakeSession([page('2026', '10'), page('2025', '', months=months)])
    with pytest.raises(sitca_expense.ContractError) as info:
        sitca_expense.fetch_page(2025, session=s)
    assert not isinstance(info.value, sitca_expense.NotPublished)


@pytest.mark.parametrize('status,label', [('ok', '備註'), ('cached', '備註'), ('failed', '失敗')])
def test_summary_labels(monkeypatch, tmp_path, status, label):
    from jobs import refresh_etf_expense as job
    path = tmp_path / 's.md'
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(path))
    job._summary({'status': status, 'year': 2025, 'errors': ['2026:公會此年度尚未公布12月']})
    assert f'- {label}：2026' in path.read_text(encoding='utf-8')
