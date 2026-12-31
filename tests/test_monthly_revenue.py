import gzip
import json
from datetime import datetime, timezone

import pytest

from scripts import collect_monthly_revenue as revenue
from scripts import probe_delisted_sources as probe

NOW = datetime(2027, 1, 5, 14, 0, tzinfo=timezone.utc)


def _row(code, value, month='11512'):
    return {**{name: '1' for name in revenue.FIELDS}, '出表日期': '1160105', '資料年月': month, '公司代號': code,
            '營業收入-當月營收': value}


def test_a_correction_is_kept_next_to_the_first_figure(tmp_path):
    assert revenue.save(tmp_path, 'sii', [_row('2330', '10'), _row('1101', '5')], NOW) == 1
    # The same figures with another print date and order are not a new version.
    assert revenue.save(tmp_path, 'sii', [_row('1101', '5'), {**_row('2330', '10'), '出表日期': '1160106'}], NOW) == 0
    later = NOW.replace(day=6)
    assert revenue.save(tmp_path, 'sii', [_row('2330', '11'), _row('1101', '5')], later) == 1
    assert revenue.save(tmp_path, 'sii', [_row('2330', '10'), _row('1101', '5')], NOW.replace(day=7)) == 1   # And back.
    files = sorted((tmp_path / 'sii/2026-12').iterdir())
    assert [f.name[:8] for f in files] == ['20270105', '20270106', '20270107']
    first = json.loads(gzip.decompress(files[0].read_bytes()))
    assert [row[3] for row in first['rows']] == ['5', '10']


@pytest.mark.parametrize('payload', [[], {}, [_row('2330', '1', '2026-12')], [_row('2330', '1'), _row('2330', '2')]])
def test_an_unexpected_file_is_refused(tmp_path, payload):
    with pytest.raises(ValueError):
        revenue.save(tmp_path, 'sii', payload, NOW)
    assert not list(tmp_path.iterdir())


def test_one_failing_exchange_does_not_lose_the_other(tmp_path, capsys):
    def get(url, params):
        if 'tpex' in url:
            raise revenue.SourceBlocked('http_403')
        return [_row('2330', '10')]
    assert revenue.main([str(tmp_path)], get) == 1   # The workflow still pushes, then shows red.
    result = json.loads(capsys.readouterr().out.split(' ', 1)[1])
    assert result['otc'] == 'SourceBlocked' and result['sii']['new_files'] == 1
    revenue.main([str(tmp_path)], get)   # Nothing new, but the log says that it was looked at.
    logs = sorted((tmp_path / 'fetches').iterdir())
    last = json.loads(logs[-1].read_text())
    assert list(last) == ['sii'] and last['sii']['printed'] == ['1160105'] and last['sii']['companies'] == 1


def test_probe_prints_counts_only(monkeypatch, capsys):
    class Reply:
        status_code = 200

        def json(self):
            return {'data': [{'date': '2022-01-01', 'revenue': 987654321, 'create_time': ''},
                             {'date': '2022-02-01', 'revenue': 987654321, 'create_time': '2022-02-08'}]}
    monkeypatch.setenv('FINMIND_TOKEN', 'secret-token')
    monkeypatch.setattr(probe.requests, 'get', lambda *a, **k: Reply())
    monkeypatch.setattr(probe, '_get_json', lambda *a: {'fields': ['資料日期', '股票代號'], 'data': [['d', '2888']]})
    monkeypatch.setattr(probe.time, 'sleep', lambda s: None)
    assert probe.main() == 0
    out = capsys.readouterr().out
    assert 'secret-token' not in out and '987654321' not in out
    seen = json.loads(out.split(' ', 1)[1])
    assert seen['finmind']['TaiwanStockMonthRevenue']['2358'] == {
        'rows': 2, 'first': '2022-01-01', 'last': '2022-02-01', 'with_create_time': 1}
    assert seen['twse_ex_rights']['2022']['probe_codes'] == ['2888']


def test_probe_stops_at_a_refusal_and_needs_a_token(monkeypatch, capsys):
    calls = []

    class Refused:
        status_code = 402
    monkeypatch.setenv('FINMIND_TOKEN', 't')
    monkeypatch.setattr(probe.requests, 'get', lambda *a, **k: calls.append(1) or Refused())
    monkeypatch.setattr(probe, '_get_json', lambda *a: {})
    monkeypatch.setattr(probe.time, 'sleep', lambda s: None)
    assert probe.main() == 1 and len(calls) == 1
    assert json.loads(capsys.readouterr().out.split(' ', 1)[1])['finmind_blocked'] == 'http_402'
    monkeypatch.delenv('FINMIND_TOKEN')
    with pytest.raises(SystemExit):
        probe.main()
