"""Item 15: the daily check of yesterday's scheduled work (jobs/schedule_watch.py)."""
from datetime import date, datetime

from app.services.freshness import TAIPEI
from jobs import schedule_watch as sw

DAY = date(2026, 12, 22)          # Tuesday.
NEXT_MORNING = datetime(2026, 12, 23, 6, 41, tzinfo=TAIPEI).timestamp()


def utc(h, m):
    """GitHub created_at for a Taipei time on DAY."""
    t = datetime(DAY.year, DAY.month, DAY.day, h, m, tzinfo=TAIPEI).astimezone(sw.timezone.utc)
    return t.strftime('%Y-%m-%dT%H:%M:%SZ')


def run(h, m, conclusion='success', status='completed'):
    return {'created_at': utc(h, m), 'status': status, 'conclusion': conclusion}


def marker(h, m):
    return {'at': datetime(DAY.year, DAY.month, DAY.day, h, m, tzinfo=TAIPEI).timestamp()}


def test_all_on_time_is_ok():
    record = sw.evaluate(DAY, {'daily.yml': [run(18, 20)], 'spark-intraday.yml': [run(13, 50)],
                               'ledger-check.yml': [run(20, 10)]},
                         {'morning': marker(11, 31), 'evening': marker(19, 31)}, NEXT_MORNING)
    assert record['problems'] == [] and all(v['state'] == 'ok' for v in record['items'].values())
    assert sw.summary_line(record) == ''


def test_missing_late_failed_and_late_push_are_named():
    record = sw.evaluate(DAY, {
        'daily.yml': [run(21, 5)],                                     # 2 h after the deadline.
        'spark-intraday.yml': [run(13, 50, 'skipped')],                # Skipped wake-ups do not count.
        'ledger-check.yml': [run(20, 10, 'failure'), run(20, 15, 'failure')],
    }, {'morning': marker(11, 31), 'evening': marker(19, 52)}, NEXT_MORNING)
    items = record['items']
    assert items['daily'] == {'state': 'late', 'minutes': 120}
    assert items['intraday'] == {'state': 'missing'}
    assert items['ledger'] == {'state': 'failed', 'runs': 2}
    assert items['evening'] == {'state': 'late', 'minutes': 12} and items['morning']['state'] == 'ok'
    assert record['problems'] == ['daily', 'evening', 'intraday', 'ledger']
    line = sw.summary_line(record)
    assert line == '\n2026-12-22 排程異常：Daily 掃描晚了 120 分、19:30 推播晚了 12 分、分鐘行情沒跑、帳本檢查失敗'


def test_green_workflow_without_a_delivered_push_is_missing():
    """A recommendations run can end green and still deliver nothing: the marker decides."""
    record = sw.evaluate(DAY, {}, {'morning': None, 'evening': marker(19, 31)}, NEXT_MORNING)
    assert record['items']['morning'] == {'state': 'missing'}


def test_a_failure_retried_successfully_is_ok_and_unreadable_github_is_unknown():
    record = sw.evaluate(DAY, {'daily.yml': [run(18, 20, 'failure'), run(18, 40)],
                               'spark-intraday.yml': None, 'ledger-check.yml': [run(20, 10)]},
                         {'morning': marker(11, 31), 'evening': marker(19, 31)}, NEXT_MORNING)
    assert record['items']['daily']['state'] == 'ok'
    assert record['items']['intraday'] == {'state': 'unknown'} and record['problems'] == []


def test_before_a_deadline_nothing_is_judged():
    evening = datetime(2026, 12, 22, 19, 0, tzinfo=TAIPEI).timestamp()
    record = sw.evaluate(DAY, {'daily.yml': [], 'spark-intraday.yml': [run(13, 50)], 'ledger-check.yml': []},
                         {'morning': marker(11, 31), 'evening': None}, evening)
    assert record['items']['daily'] == {'state': 'pending'} and record['items']['evening'] == {'state': 'pending'}
    assert record['problems'] == []


def test_runs_before_the_window_do_not_count():
    record = sw.evaluate(DAY, {'daily.yml': [run(9, 0)], 'spark-intraday.yml': [run(13, 50)],
                               'ledger-check.yml': [run(20, 10)]},
                         {'morning': marker(11, 31), 'evening': marker(19, 31)}, NEXT_MORNING)
    assert record['items']['daily'] == {'state': 'missing'}


def test_checked_once_per_day_for_the_previous_session_skipping_holidays():
    store, github = {}, []
    sessions = {date(2026, 12, 19): True, date(2026, 12, 20): False, date(2026, 12, 21): False}

    def read(key, default=None):
        return store.get(key, default)

    def claim(key, value):
        if key in store:
            return False
        store[key] = value
        return True

    def write(key, value):
        store[key] = value

    def runs(workflow, day, env):
        github.append((workflow, day))
        return []
    today = date(2026, 12, 22)
    out = sw.check_previous(today, NEXT_MORNING, session=lambda d: sessions.get(d, True), read=read,
                            claim=claim, write=write, env={}, runs=runs)
    assert {d for _, d in github} == {date(2026, 12, 19)}          # Back past the two closed days.
    assert 'morning' in out and store[sw.LATEST]['day'] == '2026-12-19'
    again = sw.check_previous(today, NEXT_MORNING, session=lambda d: sessions.get(d, True), read=read,
                              claim=claim, write=write, env={}, runs=runs)
    assert again == 'already' and len(github) == 3                  # No second GitHub read.


def test_record_holds_codes_and_numbers_only():
    import json
    record = sw.evaluate(DAY, {'daily.yml': [run(21, 5)]}, {}, NEXT_MORNING)
    text = json.dumps(record)
    assert set(record) == {'day', 'items', 'problems'} and 'http' not in text and 'token' not in text


def test_on_time_failure_fixed_only_by_a_late_retry_is_late_and_a_running_retry_is_not_ok():
    late = sw.evaluate(DAY, {'daily.yml': [run(18, 20, 'failure'), run(19, 35)],
                             'spark-intraday.yml': [run(13, 50)], 'ledger-check.yml': [run(20, 10)]},
                       {'morning': marker(11, 31), 'evening': marker(19, 31)}, NEXT_MORNING)
    assert late['items']['daily'] == {'state': 'late', 'minutes': 30}
    going = sw.evaluate(DAY, {'daily.yml': [run(18, 20, 'failure'), run(18, 40, None, 'in_progress')],
                              'spark-intraday.yml': [run(13, 50)], 'ledger-check.yml': [run(20, 10)]},
                        {'morning': marker(11, 31), 'evening': marker(19, 31)}, NEXT_MORNING)
    assert going['items']['daily'] == {'state': 'running'} and 'daily' in going['problems']


def test_unknown_calendar_or_unreadable_github_stores_nothing():
    store = {}
    def claim(key, value):
        store[key] = value
        return True
    kwargs = dict(read=lambda k, d=None: store.get(k, d), claim=claim, write=store.__setitem__, env={})
    assert sw.check_previous(DAY, NEXT_MORNING, session=lambda d: None, runs=lambda *a: [], **kwargs) is None
    assert sw.check_previous(DAY, NEXT_MORNING, session=lambda d: True, runs=lambda *a: None, **kwargs) == 'unknown'
    assert store == {}
