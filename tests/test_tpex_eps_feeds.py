"""TPEx quarterly EPS feeds: empty official sectors and the oversized ci feed."""
import json
from pathlib import Path
from unittest.mock import Mock

from app.db import get, put
from app.providers.fundamentals import OTC, is_empty_placeholder
from app.services.freshness import local_now
from jobs.refresh_data import step_health

FIXTURES = Path(__file__).parent / 'fixtures'
BASI = OTC + 'mopsfin_t187ap06_O_basi'
CI = OTC + 'mopsfin_t187ap06_O_ci'


def captured(name):
    # Captured from www.tpex.org.tw on 2026-12-09: one row, all blank except the date.
    return json.loads((FIXTURES / f'tpex_eps_placeholder_{name}.json').read_text(encoding='utf-8'))


def entry_for(result):
    """Mirror how jobs.refresh_data classifies the fundamentals step."""
    partial = any(str(r.get('status', '')).startswith('failed:') or r.get('failure') for r in result)
    return {'state': 'partial' if partial else 'finished', 'result': result}


def run_job(monkeypatch, url, fetch):
    from jobs import refresh_fundamentals as job
    monkeypatch.setattr(job, 'FEEDS', [('TWO', 'eps', url), ('TW', 'eps', 'https://other.test')])
    loader = Mock(side_effect=lambda source, **kw: fetch(source, **kw) if source.startswith(url)
                  else {'records': [], 'complete': True})
    monkeypatch.setattr(job, 'fetch_json', loader)
    result = job.run()
    tpex = [r for r in result if r["market"] == "TWO"]
    return tpex[0], loader, tpex


def test_captured_placeholders_are_recognized_for_both_variants():
    assert is_empty_placeholder({'records': captured('basi'), 'complete': True}, BASI)
    fh_a = OTC + 'mopsfin_t187ap06_O_fhA'
    assert is_empty_placeholder({'records': captured('fhA'), 'complete': True}, fh_a)


def test_placeholder_requires_complete_response_and_known_sector():
    rows = captured('basi')
    assert not is_empty_placeholder({'records': rows, 'complete': False}, BASI)
    # The general-industry feed always has companies; blank there is a real problem.
    assert not is_empty_placeholder({'records': rows, 'complete': True}, CI)


def test_renamed_header_or_date_only_row_is_not_a_placeholder():
    renamed = dict(captured('basi')[0])
    renamed['基本每股盈餘'] = renamed.pop('基本每股盈餘（元）')
    assert not is_empty_placeholder({'records': [renamed], 'complete': True}, BASI)
    assert not is_empty_placeholder({'records': [{'Date': '1151208'}], 'complete': True}, BASI)
    no_date = {k: v for k, v in captured('basi')[0].items() if k != 'Date'}
    assert not is_empty_placeholder({'records': [no_date], 'complete': True}, BASI)
    populated = dict(captured('basi')[0], SecuritiesCompanyCode='5820')
    assert not is_empty_placeholder({'records': [populated], 'complete': True}, BASI)
    assert not is_empty_placeholder({'records': captured('basi') * 2, 'complete': True}, BASI)


def test_empty_sector_is_ok_and_keeps_canonical_endpoint(monkeypatch):
    key = 'fundamentals:feed:' + BASI
    put(key, {'next_attempt': 0, 'source': BASI + 'A'})
    row, loader, result = run_job(monkeypatch, BASI, lambda s, **k: {'records': captured('fhA' if s.endswith('A') else 'basi'), 'complete': True})
    assert loader.call_args_list[0].args[0] == BASI + 'A'
    assert row['status'].startswith('empty') and 'failure' not in row
    assert 'source' not in get(key) and get(key)['empty'] is True
    assert step_health(entry_for(result)) == 'ok'


def test_renamed_header_on_empty_sector_is_still_broken(monkeypatch):
    renamed = dict(captured('basi')[0])
    renamed['EPS'] = renamed.pop('基本每股盈餘（元）')
    row, _, result = run_job(monkeypatch, BASI, lambda s, **k: {'records': [renamed], 'complete': True})
    assert row['failure']['error_code'] == 'contract'
    assert step_health(entry_for(result)) == 'broken'


def test_populated_row_with_invalid_eps_is_broken(monkeypatch):
    today = local_now().date()
    bad = {'Date': str(today), 'SecuritiesCompanyCode': '6488', 'CompanyName': 'x', 'Year': 'abc',
           'Season': '3', '基本每股盈餘（元）': '2.5'}
    row, _, result = run_job(monkeypatch, CI, lambda s, **k: {'records': [bad], 'complete': True})
    assert row['failure']['error_code'] == 'contract'
    assert step_health(entry_for(result)) == 'broken'


def test_ci_feed_uses_three_mib_budget_and_variant_too(monkeypatch):
    from jobs.refresh_fundamentals import max_bytes
    assert max_bytes(CI) == 3145728
    assert max_bytes(BASI) == 1048576
    today = local_now().date()
    rows = [{'Date': str(today), 'SecuritiesCompanyCode': '8299', 'CompanyName': '群聯',
             'Year': str(today.year - 1911), 'Season': '3', '基本每股盈餘（元）': '30.1'}]
    put('fundamentals:feed:' + CI, {'next_attempt': 0, 'source': CI + 'A'})
    _, loader, _ = run_job(monkeypatch, CI, lambda s, **k: {'records': rows, 'complete': True})
    assert loader.call_args_list[0].args[0] == CI + 'A'
    assert loader.call_args_list[0].kwargs['max_bytes'] == 3145728


def test_truncated_feed_with_rows_is_degraded_not_ok(monkeypatch):
    today = local_now().date()
    rows = [{'Date': str(today), 'SecuritiesCompanyCode': '1240', 'CompanyName': '茂生農經',
             'Year': str(today.year - 1911), 'Season': '3', '基本每股盈餘（元）': '3.63'}]
    row, _, result = run_job(monkeypatch, CI, lambda s, **k: {'records': rows, 'complete': False, 'reason': '大小預算'})
    assert row['status'].startswith('1筆') and row['failure']['error_code'] == 'budget'
    assert get('fundamentals:index:TWO')['1240']['fields']['eps']['value'] == 3.63
    assert step_health(entry_for(result)) == 'degraded'


def test_truncated_feed_without_rows_does_not_switch_variant(monkeypatch):
    junk = [{'Date': '1151208'}]
    row, _, result = run_job(monkeypatch, CI, lambda s, **k: {'records': junk, 'complete': False, 'reason': '時間預算'})
    assert row['failure']['error_code'] == 'budget'
    assert 'source' not in get('fundamentals:feed:' + CI)
    assert step_health(entry_for(result)) == 'degraded'


def test_orchestrator_promotes_truncated_fundamentals_to_degraded(monkeypatch):
    import subprocess
    from jobs import refresh_data
    rows = [{'market': 'TWO', 'category': 'eps', 'status': '782筆；完整=False',
             'failure': {'error_code': 'budget', 'stage': '共享基本面', 'reason': 'x'}},
            {'market': 'TWO', 'category': 'eps', 'status': 'empty：官方回報此產業目前沒有上櫃公司'}]
    done = subprocess.CompletedProcess([], 0, stdout=json.dumps(rows, ensure_ascii=False) + '\n', stderr='')
    monkeypatch.setattr(refresh_data, 'STEPS', ['fundamentals'])
    monkeypatch.setattr(refresh_data.subprocess, 'run', lambda *a, **k: done)
    outcome = refresh_data.run()
    assert outcome['steps']['fundamentals']['state'] == 'partial'
    assert outcome['health'] == 'degraded'
