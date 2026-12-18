from datetime import date, datetime
from zoneinfo import ZoneInfo

import jobs.refresh_history as job

PLAN = [date(2026, 12, 1), date(2026, 11, 1), date(2026, 10, 1), date(2026, 9, 1)]
TAIPEI = ZoneInfo('Asia/Taipei')


def weekday_calendar(key, default=None):
    """A read() for trading_calendar.session: weekdays open, no overrides."""
    if key == 'recommendations:session_overrides':
        return {}
    year = int(key.rsplit(':', 1)[-1]) if key[-4:].isdigit() else None
    if year is None:
        return default
    from datetime import timedelta
    day, closed = date(year, 1, 1), []
    while day.year == year:
        if day.weekday() >= 5:
            closed.append(day.isoformat())
        day += timedelta(days=1)
    return {'year': year, 'closed': closed, 'opened': []}


def at(iso, hour=20):
    return datetime.combine(date.fromisoformat(iso), datetime.min.time(), TAIPEI).replace(hour=hour).timestamp()


def record(last, fetched):
    return {'at': at(fetched), 'data': [{'date': last, 'close': 1.0}]}


def test_calendar_key_matches_fixture():
    from app.services.trading_calendar import session
    assert session(date(2026, 12, 12), weekday_calendar) is False
    assert session(date(2026, 12, 11), weekday_calendar) is True


def test_last_closed_session_waits_for_the_close():
    assert job.last_closed_session(datetime(2026, 12, 14, 10, tzinfo=TAIPEI), weekday_calendar) == date(2026, 12, 11)
    assert job.last_closed_session(datetime(2026, 12, 14, 16, tzinfo=TAIPEI), weekday_calendar) == date(2026, 12, 14)


def test_expected_last_rows_per_month():
    out = job.expected_last_rows(PLAN, date(2026, 12, 14), weekday_calendar)
    assert out == {date(2026, 12, 1): '2026-12-14', date(2026, 11, 1): '2026-11-30',
                   date(2026, 10, 1): '2026-10-30', date(2026, 9, 1): '2026-09-30'}
    # Before the first session of a month the current month has no requirement.
    early = [date(2027, 1, 1)] + PLAN[:3]
    assert date(2027, 1, 1) not in job.expected_last_rows(early, date(2026, 12, 31), weekday_calendar)


def test_lagging_current_month_comes_first_then_partial_older_then_missing():
    expected = job.expected_last_rows(PLAN, date(2026, 12, 14), weekday_calendar)
    now = at('2026-12-14', 21)
    records = {PLAN[0]: record('2026-12-08', '2026-12-08'),      # behind
               PLAN[1]: record('2026-11-20', '2026-11-20'),      # cached part-way
               PLAN[2]: None,                                    # missing
               PLAN[3]: record('2026-09-30', '2026-12-10')}      # complete, fresh
    assert job.month_priority(PLAN, records, expected, now) == [(0, PLAN[0]), (1, PLAN[1]), (2, PLAN[2])]


def test_month_fetched_after_close_without_the_row_is_not_refetched_in_a_loop():
    expected = job.expected_last_rows(PLAN, date(2026, 12, 14), weekday_calendar)
    now = at('2026-12-14', 21)
    # Suspended stock: fetched after the 12-14 close, still ends 12-08.
    records = {PLAN[0]: {'at': now - 60, 'data': [{'date': '2026-12-08', 'close': 1.0}]},
               PLAN[1]: record('2026-11-30', '2026-12-10'), PLAN[2]: record('2026-10-30', '2026-12-10'),
               PLAN[3]: record('2026-09-30', '2026-12-10')}
    assert job.month_priority(PLAN, records, expected, now) == []
    # An hour later the current month expires normally (rank 3), once.
    assert job.month_priority(PLAN, records, expected, now + 3600) == [(3, PLAN[0])]


def test_unknown_calendar_falls_back_to_expiry():
    now = at('2026-12-14', 20) + 1800
    records = {PLAN[0]: record('2026-12-08', '2026-12-14'), PLAN[1]: record('2026-11-20', '2026-11-20'),
               PLAN[2]: record('2026-10-30', '2026-12-13'), PLAN[3]: record('2026-09-30', '2026-12-13')}
    assert job.month_priority(PLAN, records, {}, now) == [(3, PLAN[1])]
