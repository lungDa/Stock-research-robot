"""資料狀態 lists the user's own tracked stocks with a data gap (private, from their report)."""
from app.channels import commands


def test_gap_lines_name_symbols_and_reasons(monkeypatch):
    report = {'as_of': '2026-12-22', 'gaps': {'2383.TW': ['minute:thin_session'],
                                              '00919.TW': ['month:all_cached_months_empty', 'minute:missing'],
                                              '1101.TW': ['month:weird_code']}}
    monkeypatch.setattr(commands, 'get', lambda key, default=None: report if key == 'four_rankings:latest:U1' else default)
    text = commands._gap_lines('U1')
    assert '追蹤清單缺漏 3 檔（行情日 2026-12-22）' in text
    assert '分鐘線成交分鐘不足（已存，不列入當沖）' in text
    assert '日線官方月檔是空的（原因未確認）、分鐘線未取得' in text
    assert '日線其他缺口' in text


def test_gap_lines_empty_without_gaps(monkeypatch):
    monkeypatch.setattr(commands, 'get', lambda key, default=None: {'gaps': {}})
    assert commands._gap_lines('U1') == ''
    monkeypatch.setattr(commands, 'get', lambda key, default=None: default)
    assert commands._gap_lines('U1') == ''
