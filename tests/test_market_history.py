from datetime import date, timedelta
import gzip
import json

import pytest
import requests

from app.providers.year_end_close import SourceBlocked
from scripts import collect_market_history as collector
from scripts.report_survivorship import compare, load_history

DAY = date(2026, 3, 2)


def _otc(day, count=600, empty=False):
    fields = ['代號', '名稱', '收盤', '漲跌', '開盤', '最高', '最低', '成交股數', '成交金額(元)', '次日 參考價']
    data = [[str(1000 + i), f'公司{i}', '10.50', '+0.50 ', '10.00', '11.00', '9.90', '1,234,000', '12,000', '10.50']
            for i in range(count)] + [['00679B', '債', '30', '0', '30', '30', '30', '1', '30', '30'],
                                      ['8888', '沒成交', '---', '--- ', '---', '---', '---', '0', '0', '9.00']]
    return {'stat': 'ok', 'date': day.strftime('%Y%m%d'),
            'tables': [{'title': '上櫃股票行情', 'fields': fields, 'data': [] if empty else data,
                        'totalCount': 0 if empty else len(data)}]}


def _twse(day, count=600):
    fields = ['證券代號', '證券名稱', '成交股數', '成交筆數', '成交金額', '開盤價', '最高價', '最低價', '收盤價',
              '漲跌(+/-)', '漲跌價差']
    data = [[str(2000 + i), f'公司{i}', '5,000', '3', '50,000', '10.00', '10.20', '9.90', '10.10',
             '<p style= color:red>+</p>', '0.10'] for i in range(count)]
    title = f'{day.year - 1911}年{day.month:02d}月{day.day:02d}日 每日收盤行情(全部(不含權證、牛熊證))'
    return {'stat': 'OK', 'date': day.strftime('%Y%m%d'),
            'tables': [{'title': '指數', 'fields': ['指數'], 'data': []}, {'title': title, 'fields': fields, 'data': data}]}


def test_rows_keep_companies_only_and_the_published_strings():
    rows = collector.rows_of('otc', _otc(DAY), DAY)
    assert len(rows) == 601 and rows[0] == ['1000', '公司0', '10.00', '11.00', '9.90', '10.50', '1234000', '12000',
                                            '', '+0.50', '10.50']
    assert rows[-1][:6] == ['8888', '沒成交', '---', '---', '---', '---']   # Listed but no trade: still recorded.
    assert collector.rows_of('sii', _twse(DAY), DAY)[0][-3:] == ['+', '0.10', '']
    assert collector.rows_of('otc', _otc(DAY, empty=True), DAY) is None
    with pytest.raises(ValueError):
        collector.rows_of('otc', _otc(DAY), date(2026, 3, 3))   # Another day's report.
    with pytest.raises(ValueError):
        collector.rows_of('otc', _otc(DAY, count=10), DAY)


def test_collection_resumes_and_never_rewrites(tmp_path):
    asked = []

    def get(market, day):
        asked.append(day)
        return _otc(day, empty=day == date(2026, 2, 27))

    run = lambda **more: collector.collect(tmp_path, 'otc', date(2026, 2, 26), DAY, 1e18, sleep=lambda s: None,
                                           **{'today': date(2026, 6, 1), 'get': get, **more})
    # An empty answer of the last days may only be a late report: not remembered as a closed day.
    late = run(today=date(2026, 3, 3), get=lambda m, d: _otc(d, empty=True))
    assert late['empty_recent'] == 4 and not list(tmp_path.rglob('*.closed'))
    assert run() == {'saved': 3, 'closed': 1, 'failed': [], 'stopped': None}
    assert asked == [DAY, date(2026, 2, 28), date(2026, 2, 27), date(2026, 2, 26)]   # Newest first, no Sunday.
    first = (tmp_path / 'otc/2026/2026-03-02.csv.gz').read_bytes()
    assert run()['saved'] == 0 and len(asked) == 4
    assert (tmp_path / 'otc/2026/2026-03-02.csv.gz').read_bytes() == first
    assert gzip.decompress(first).decode().startswith('code,name,open')


def test_a_refusal_stops_at_once_and_repeated_errors_stop_too(tmp_path):
    calls = []

    def refuse(market, day):
        calls.append(day)
        raise SourceBlocked('http_429')

    args = dict(sleep=lambda s: None)
    result = collector.collect(tmp_path, 'sii', date(2026, 1, 1), DAY, 1e18, get=refuse, **args)
    assert result['stopped'] == 'http_429' and len(calls) == 1
    result = collector.collect(tmp_path, 'sii', date(2026, 1, 1), DAY, 1e18, get=lambda m, d: {}, **args)
    assert result['stopped'] == 'failures' and len(result['failed']) == collector.MAX_FAILURES
    assert not list(tmp_path.rglob('*.csv.gz'))
    assert collector.collect(tmp_path, 'sii', date(2026, 1, 1), DAY, -1, get=refuse, **args)['stopped'] == 'time'


def test_an_exchange_that_does_not_answer_is_asked_again_and_given_rest(tmp_path):
    calls, waits = [], []

    def silent(market, day):
        calls.append(day)
        raise requests.ConnectionError

    result = collector.collect(tmp_path, 'otc', date(2025, 1, 1), DAY, 1e18, get=silent, sleep=waits.append)
    assert result['stopped'] == 'failures' and waits.count(collector.REST_SECONDS) == collector.MAX_RESTS
    days = collector.MAX_FAILURES * (collector.MAX_RESTS + 1)
    assert len(result['failed']) == days and len(calls) == 3 * days and result['retries'] == 2 * days
    # No wait may run past the time budget.
    result = collector.collect(tmp_path, 'otc', date(2025, 1, 1), DAY, 5, get=silent, sleep=waits.append, clock=lambda: 0)
    assert 'retries' not in result and result['stopped'] == 'failures' and len(result['failed']) == collector.MAX_FAILURES


def test_a_day_that_answers_the_second_time_is_saved(tmp_path):
    answers = iter([requests.ReadTimeout(), _otc(DAY)])

    def get(market, day):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer
    result = collector.collect(tmp_path, 'otc', DAY, DAY, 1e18, get=get, sleep=lambda s: None)
    assert result['saved'] == 1 and result['failed'] == [] and result['retries'] == 1


def test_official_delisting_lists_are_read_with_the_reason():
    def get(url, params):
        if url == collector.TWSE_DELISTED:
            return [{'DelistingDate': '115/03/27', 'Company': '甲', 'Code': '3454'},
                    {'DelistingDate': '109/03/27', 'Company': '舊', 'Code': '1111'},
                    {'DelistingDate': '115/03/27', 'Company': '債', 'Code': '00679B'}]
        fields = ['股票代號', '公司名稱', '終止上櫃日期', '終止上櫃原因', '公司資料網址']
        return {'tables': [{'fields': fields, 'data': [['8420', '乙', '115-01-05', '規則第15條之12', '']]}]}
    assert collector.delisted(2026, 2026, get, lambda s: None) == {
        'sii': {'3454': ['2026-03-27', '甲', '']}, 'otc': {'8420': ['2026-01-05', '乙', '規則第15條之12']}}


def test_history_tells_moves_from_delistings_and_counts_coverage(tmp_path):
    days = [str(day) for day in (date(2026, 1, 1) + timedelta(i) for i in range(196)) if day.weekday() < 5][:140]

    def row(code, price, name=None):
        return [code, name or code, price, price, price, price, '1000' if price != '--' else '0', '0', '', '0', '']
    for i, day in enumerate(days):
        otc = [row('1111', '10')] + [row('3333', '30')] * (i < 40) + [row('2222', '20')] * (i < 70)
        otc += [row('4444', '--' if i == 35 else '5')] * (i < 70)   # One halted day: 35 and 34 in a row.
        otc += [row('6666', '6', '舊公司')] * (i < 70)
        sii = [row('3333', '31')] * (i >= 40) + [row('6666', '60', '新公司')] * (i >= 72) + [row('9999', '9')]
        if i == 100:   # Neither exchange answered that day.
            continue
        collector.write(tmp_path / 'otc/2026' / f'{day}.csv.gz', otc)
        if i:
            collector.write(tmp_path / 'sii/2026' / f'{day}.csv.gz', sii)
    with pytest.raises(SystemExit, match='delisting list'):
        load_history(tmp_path)
    (tmp_path / 'delisted').mkdir()
    (tmp_path / 'delisted/2026-11-01-from-2015.json').write_text(json.dumps({'sii': {'2222': ['2026-12-01', '後來的公司', '']}, 'otc': {
        '2222': [days[70], '乙', 'r'], '3333': [days[40], '丙', '轉上市']}}))
    (tmp_path / 'delisted/2026-12-31-from-2021.json').write_text(json.dumps({
        'sii': {'5555': ['2026-12-01', '戊', '']},
        'otc': {'4444': [days[70], '丁', 'r'], '2222': [days[120], '再後來', 'r'], '6666': [days[70], '己', 'r']}}))
    with pytest.raises(SystemExit):
        load_history(tmp_path / 'delisted')
    stocks, gone, sessions, coverage = load_history(tmp_path)
    assert days[100] in sessions and len(sessions) == 140   # Not collected: a gap in every average.
    assert compare(stocks, gone, sessions)['sessions'][2] == 140
    assert gone == {'2222': days[70], '4444': days[70], '6666': days[70]}
    assert len(stocks['3333']) == 139 and coverage['uncollected_weekdays'] == 1 and stocks['3333'][40][1] == 31.0   # The move keeps one history.
    assert len(stocks['6666']) == 70 and stocks['6666'][-1][1] == 6.0   # The code's new owner is not this stock.
    assert (coverage['delisted'], coverage['covered']) == (3, 2)
    assert coverage['missing']['4444']['longest_run_of_traded_sessions'] == 35
    assert coverage['moved_to_twse'] == ['3333'] and coverage['code_used_again_later'] == ['6666']
    assert coverage['outside_the_dates'] == ['2222', '5555'] and coverage['days_of_one_market_only'] == 1


def test_only_silence_and_server_errors_are_asked_again(tmp_path):
    def answered(status):
        reply = requests.Response()
        reply.status_code = status
        return requests.HTTPError(response=reply)
    assert collector.unanswered(requests.ConnectTimeout()) and collector.unanswered(answered(522))
    assert not collector.unanswered(answered(401)) and not collector.unanswered(ValueError())
