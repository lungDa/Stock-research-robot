import hashlib
import json

import pytest

from scripts import check_intraday_slippage as check


def test_reference_month_guards(tmp_path, monkeypatch):
    archive = tmp_path / 'archive.csv'
    archive.write_text('Datetime,Open,High,Low,Close,Volume\n')
    monkeypatch.setitem(check.ARCHIVE_SHA256, '2330', hashlib.sha256(archive.read_bytes()).hexdigest())
    official = tmp_path / 'official.json'
    source = dict(stat='OK', title='113年04月 2330 台積電', date='20240401',
                  fields=['日期'], data=[['113/04/01']])
    official.write_text(json.dumps(source))
    with pytest.raises(ValueError, match='incorrect TWSE'):
        check.evaluate(archive, official)
    result = check.evaluate(archive, official, '2024-04')
    assert result['sessions'] == 0 and '2024-04-01' in result['rejected']
    for dates in ([['113/04/01'], ['113/04/01']], [['113/05/01']]):
        official.write_text(json.dumps({**source, 'data': dates}))
        with pytest.raises(ValueError, match='duplicate or out-of-month'):
            check.evaluate(archive, official, '2024-04')


def test_symbol_and_price_guards(tmp_path, monkeypatch):
    assert check.archive_price('49.04999923706055') == 49.05
    assert check.archive_price('49.045') == 49.045
    archive = tmp_path / 'archive.csv'
    archive.write_text('Datetime,Open,High,Low,Close,Volume\n')
    monkeypatch.setitem(check.ARCHIVE_SHA256, '2303', hashlib.sha256(archive.read_bytes()).hexdigest())
    official = tmp_path / 'official.json'
    official.write_text(json.dumps(dict(stat='OK', title='113年04月 2330 台積電', date='20240401',
                                        fields=['日期'], data=[['113/04/01']])))
    with pytest.raises(ValueError, match='incorrect TWSE'):
        check.evaluate(archive, official, '2024-04', '2303')
    with pytest.raises(ValueError, match='checksum'):
        check.evaluate(archive, official, '2024-04', '2330')
