import pytest
from scripts import fetch_twse_evidence_inputs as tool


def test_refuses_too_many_or_duplicate_reports_before_downloading(monkeypatch, tmp_path):
    monkeypatch.setattr(tool, 'fetch', lambda *a: pytest.fail('must not download'))
    months = [f'{2020 + i // 12}-{i % 12 + 1:02d}' for i in range(33)]   # 3 x 33 = 99 > 96
    with pytest.raises(SystemExit):
        tool.main([str(tmp_path), '--symbols', '2002', '2303', '2330', '--months', *months])
    with pytest.raises(SystemExit):
        tool.main([str(tmp_path), '--symbols', '2002', '2330', '--months', '2024-07', '2024-07'])


def test_accepts_the_pre_registered_window(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(tool, 'fetch', lambda out, symbols, months: seen.append((symbols, months)) or [1] * 63)
    months = [f'{2024 + (6 + i) // 12}-{(6 + i) % 12 + 1:02d}' for i in range(21)]
    assert months[0] == '2024-07' and months[-1] == '2026-03'
    assert tool.main([str(tmp_path), '--symbols', '2002', '2303', '2330', '--months', *months]) == 0
    assert seen == [(['2002', '2303', '2330'], months)]
