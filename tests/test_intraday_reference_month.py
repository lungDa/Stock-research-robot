import hashlib
import json

import pytest

from scripts import check_intraday_slippage as check


def test_reference_month_guards(tmp_path, monkeypatch):
    archive = tmp_path / 'archive.csv'
    archive.write_text('Datetime,Open,High,Low,Close,Volume\n')
    monkeypatch.setattr(check, 'ARCHIVE_SHA256', hashlib.sha256(archive.read_bytes()).hexdigest())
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
