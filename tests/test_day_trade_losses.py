from datetime import date

import pytest

from scripts import report_day_trade_losses as losses


def _archive(path, code, jump):
    lines = ['Datetime,Open,High,Low,Close,Volume']
    for day in (f'2026-03-{day:02d}' for day in range(2, 28)):
        for i in range(53):
            hour, minute = divmod(9 * 60 + 5 * i, 60)
            price = 100 + (jump if i > 25 else 0)
            volume = 9000 if i == 26 else 1000
            lines.append(f'{day} {hour:02d}:{minute:02d}:00+08:00,{price},{price},{price},{price},{volume}')
    (path / f'{code}.csv').write_text('\n'.join(lines))


def test_costs_add_up_and_the_market_is_the_sample_mean(tmp_path):
    _archive(tmp_path, '2330', 1)
    _archive(tmp_path, '2303', 2)
    out = losses.report(tmp_path, date(2026, 3, 27))
    assert out['signals'] == 2 * 25 and out['exploratory'] is True   # The first day has no reference.
    hour = out['exits']['60m']
    assert hour['gross'] == 0 and hour['market'] == 0
    assert hour['gross'] + hour['slippage'] + hour['commission'] + hour['tax'] == pytest.approx(hour['net'], abs=.03)
    assert hour['tax'] == pytest.approx(-30, abs=1) and hour['commission'] == pytest.approx(-28.5, abs=.5)
    with pytest.raises(ValueError):
        losses.report(tmp_path, date(2027, 1, 1))


def test_error_is_clustered_by_day():
    same_day = losses.clustered([1, 1, -1, -1], ['a', 'a', 'b', 'b'])
    apart = losses.clustered([1, 1, -1, -1], ['a', 'b', 'c', 'd'])
    assert same_day[0] == apart[0] == 0 and same_day[1] > apart[1]
