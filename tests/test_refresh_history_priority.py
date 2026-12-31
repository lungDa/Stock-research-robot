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


def test_min_fetched_at_refetches_a_copy_inside_its_ttl():
    import time
    from app.db import put
    from app.providers import taiwan_official as official
    put('official:month:TW:9999:202612', {'at': time.time() - 60, 'data': [{'date': '2026-12-08'}]})
    calls = []
    def loader():
        calls.append(1)
        return [{'date': '2026-12-14'}]
    assert official.cached('month:TW:9999:202612', 3600, loader) == [{'date': '2026-12-08'}]
    assert calls == []
    assert official.cached('month:TW:9999:202612', 3600, loader, min_fetched_at=time.time() - 30) == [{'date': '2026-12-14'}]
    assert calls == [1]


def _setup(monkeypatch, symbol, want_for_current=True):
    """Real run -> month -> cached path; only the HTTP call (_request) is fake."""
    import time
    from app.db import put
    from app.providers import taiwan_official as official
    from app.services.data_queue import enqueue
    enqueue(symbol)
    now = time.time()
    today = job.datetime.now(job.ZoneInfo('Asia/Taipei')).date()
    plan = job.months(today)
    want = today.isoformat()
    monkeypatch.setattr(job, 'published_at', lambda day: now - 600)
    monkeypatch.setattr(job, 'last_closed_session', lambda local, read: today)
    monkeypatch.setattr(job, 'expected_last_rows',
                        lambda plan_, latest, read: {plan[0]: want} if want_for_current else {})
    rebuilt = []
    monkeypatch.setattr(job, '_rebuild', rebuilt.append)
    served = {}   # YYYYMM -> list of ISO dates the fake TWSE returns
    calls = []
    def request(url, params=None, **options):
        key = params['date'][:6]
        calls.append(key)
        if served.get(key) == 'fail':
            raise RuntimeError('source down')
        if served.get(key + ':timeouts', 0) > 0:
            import requests
            served[key + ':timeouts'] -= 1
            raise requests.ReadTimeout('slow')
        roc = lambda iso: f"{int(iso[:4]) - 1911}/{iso[5:7]}/{iso[8:]}"
        return {'stat': 'OK', 'fields': ['日期', '成交股數', '收盤價'],
                'data': [[roc(d), '1,000', '10.00'] for d in served.get(key, [])]}
    monkeypatch.setattr(official, '_request', request)
    code = symbol.split('.')[0]
    def seed(first, dates, at):
        put(f'official:month:TW:{code}:{first:%Y%m}',
            {'at': at, 'data': [{'date': d, 'close': 10.0, 'volume': 1000.0} for d in dates]})
    return now, today, plan, want, served, calls, rebuilt, seed


def test_run_refetches_lagging_month_through_the_real_cache_path(monkeypatch):
    """A current month fetched 30 min ago (inside the 1 h TTL) but before the
    close was published is fetched again through month() -> cached() ->
    _request, counted as network and repaired, and rebuilt."""
    from app.db import get
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9998.TW')
    seed(plan[0], ['2000-01-01'], now - 1800)
    for first in plan[1:]:
        seed(first, [first.isoformat()], now)
    served[f'{plan[0]:%Y%m}'] = [want]
    result = job.run()
    assert calls == [f'{plan[0]:%Y%m}']
    assert (result['network'], result['cache_hits'], result['repaired'], result['still_missing']) == (1, 0, 1, 0)
    assert result['state'] == 'finished' and rebuilt == ['9998.TW']
    assert get('history:state:9998.TW')['rebuild'] is False
    assert job.run()['attempted'] == 0


def test_official_month_still_lacking_the_session_is_unresolved_not_finished(monkeypatch):
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9996.TW')
    seed(plan[0], ['2000-01-01'], now - 1800)
    for first in plan[1:]:
        seed(first, [first.isoformat()], now)
    if plan[0].isoformat() == want:
        import pytest; pytest.skip('needs a session before today in this month')
    served[f'{plan[0]:%Y%m}'] = [plan[0].isoformat()]   # official file still behind
    result = job.run()
    assert result['still_missing'] == 1 and result['repaired'] == 0 and result['unresolved'] == 1
    assert result['state'] == 'partial'
    # Fetched after the close: it waits for ordinary expiry (no loop), and
    # the gap is still reported, so the run stays partial.
    second = job.run()
    assert second['attempted'] == 0 and second['unresolved'] == 1 and second['state'] == 'partial'


def test_ordinary_expiry_of_a_complete_month_is_not_a_repair(monkeypatch):
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9995.TW')
    seed(plan[0], [want], now - 7200)   # complete, expired (1 h TTL)
    for first in plan[1:]:
        seed(first, [first.isoformat()], now)
    served[f'{plan[0]:%Y%m}'] = [want]
    result = job.run()
    assert result['network'] == 1 and result['repaired'] == 0 and result['state'] == 'finished'


def test_rebuild_flag_is_persisted_and_resumed_by_a_run_with_no_fetches(monkeypatch):
    import pytest
    from app.db import get
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9994.TW', want_for_current=False)
    seed(plan[0], [], 0)   # expired current month
    for first in plan[1:]:
        seed(first, [first.isoformat()], now)
    def crash(symbol):
        raise RuntimeError('run cut short during rebuild')
    monkeypatch.setattr(job, '_rebuild', crash)
    with pytest.raises(RuntimeError):
        job.run()
    assert get('history:state:9994.TW')['rebuild'] is True
    monkeypatch.setattr(job, '_rebuild', rebuilt.append)
    result = job.run()
    assert result['attempted'] == 0 and rebuilt == ['9994.TW'] and result['state'] == 'finished'
    assert get('history:state:9994.TW')['rebuild'] is False


def test_partial_failure_still_rebuilds_fetched_months_and_stays_partial(monkeypatch):
    from app.db import get
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9993.TW', want_for_current=False)
    served[f'{plan[1]:%Y%m}'] = 'fail'
    result = job.run()   # four missing months: first ok, second fails
    assert result['network'] == 1 and result['failed'] == 1
    # Counted by exception class only, adding up to failed.
    assert sum(result['failed_reasons'].values()) == result['failed'] and all(
        name.isidentifier() for name in result['failed_reasons'])
    assert rebuilt == ['9993.TW'] and result['state'] == 'partial'
    assert get('history:state:9993.TW')['state'] == 'partial'


def test_cooling_symbols_keep_the_run_partial(monkeypatch):
    from app.db import put
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9992.TW', want_for_current=False)
    put('history:state:9992.TW', {'next_attempt': now + 300, 'state': 'partial'})
    result = job.run()
    assert result['attempted'] == 0 and result['cooling_symbols'] == 1 and result['state'] == 'partial'




def test_run_killed_after_the_month_write_still_rebuilds_next_time(monkeypatch):
    """The flag is written before month() can write the cache."""
    import pytest
    from app.db import get
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9991.TW', want_for_current=False)
    seed(plan[0], [], 0)
    for first in plan[1:]:
        seed(first, [first.isoformat()], now)
    real = job.month
    def killed(*args, **options):
        real(*args, **options)          # cache written ...
        raise KeyboardInterrupt         # ... then the process stops
    monkeypatch.setattr(job, 'month', killed)
    with pytest.raises(KeyboardInterrupt):
        job.run()
    assert get('history:state:9991.TW')['rebuild'] is True
    monkeypatch.setattr(job, 'month', real)
    result = job.run()
    assert result['attempted'] == 0 and rebuilt == ['9991.TW'] and result['state'] == 'finished'


def test_rebuild_reports_why_nothing_changed():
    from app.db import put
    assert job._rebuild('9990.TW') == 'no_quote'
    put('quote:9990.TW', {'symbol': '9990.TW', 'date': '2026-12-14', 'price': 1.0})
    assert job._rebuild('9990.TW') == 'months_incomplete'


def test_real_rebuild_keeps_a_close_conflict_pending_until_it_clears(monkeypatch):
    """Real _rebuild: a month close that disagrees with the quote's close is
    not a finished rebuild; once the month agrees, the run finishes."""
    import time
    from app.db import get, put
    from app.services.data_queue import enqueue
    enqueue('9989.TW')
    today = job.datetime.now(job.ZoneInfo('Asia/Taipei')).date()
    plan = job.months(today)
    now = time.time()
    monkeypatch.setattr(job, 'expected_last_rows', lambda plan_, latest, read: {})
    day = plan[0].isoformat()
    def seed(close):
        for first in plan:
            dates = [day] if first == plan[0] else [first.isoformat()]
            put(f'official:month:TW:9989:{first:%Y%m}',
                {'at': time.time(), 'data': [{'date': d, 'close': close, 'volume': 1000.0} for d in dates]})
    seed(10.0)
    put('quote:9989.TW', {'symbol': '9989.TW', 'date': day, 'price': 11.0, 'history_cache_stamp': 0})
    put('history:state:9989.TW', {'rebuild': True, 'state': 'partial', 'next_attempt': 0})
    assert job._rebuild('9989.TW') == 'close_conflict'
    result = job.run()
    assert result['rebuild_outcomes'] == {'close_conflict': 1} and result['state'] == 'partial'
    assert get('history:state:9989.TW')['rebuild'] is True
    put('quote:9989.TW', {'symbol': '9989.TW', 'date': day, 'price': 10.0, 'history_cache_stamp': now + 3600})
    result = job.run()
    assert result['rebuild_outcomes'] == {'up_to_date': 1} and result['state'] == 'finished'


def test_routine_expiry_left_over_is_not_pending_and_does_not_keep_the_run_partial(monkeypatch):
    """12-23 Daily: 'pending': 14 with by_priority {'3': 8}. Every one of those was the ordinary
    re-check of a month that already held its sessions, reported as if data were missing.
    Leftover rank 3 work is routine_due; pending counts real gaps (ranks 0-2) only."""
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9990.TW', want_for_current=False)
    for first in plan:   # Complete months, all past their expiry.
        seed(first, [first.isoformat()], now - 8 * 86400)
        served[f'{first:%Y%m}'] = [first.isoformat()]
    monkeypatch.setattr(job, 'MAX_REQUESTS', 1)
    result = job.run()
    assert result['attempted'] == 1 and result['by_priority'] == {'3': 1}
    assert result['pending'] == 0 and result['routine_due'] == 3
    assert result['state'] == 'finished'


def test_a_real_gap_left_over_is_still_pending(monkeypatch):
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9989.TW', want_for_current=False)
    for first in plan[2:]:
        seed(first, [first.isoformat()], now)
    monkeypatch.setattr(job, 'MAX_REQUESTS', 1)   # Two months missing (rank 2), one fetched.
    served[f'{plan[0]:%Y%m}'] = [plan[0].isoformat()]
    result = job.run()
    assert result['pending'] == 1 and result['state'] == 'partial'


def test_an_expired_month_still_missing_its_session_stays_pending_when_not_reached(monkeypatch):
    """Codex: rank 3 also covers an expired month fetched after the close that still lacks the
    expected session; left over, that is a real gap, not a routine re-check."""
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9988.TW')
    monkeypatch.setattr(job, 'published_at', lambda day: now - 3 * 3600)
    seed(plan[0], ['2000-01-01'], now - 2 * 3600)          # after the close, lacks want, expired
    for first in plan[1:]:
        seed(first, [first.isoformat()], now)
    monkeypatch.setattr(job, 'MAX_REQUESTS', 0)
    result = job.run()
    assert result['attempted'] == 0 and result['pending'] == 1 and result['routine_due'] == 0
    assert result['state'] == 'partial'


def test_a_real_gap_in_rank_3_is_fetched_before_routine_rechecks(monkeypatch):
    """12-30 18:20 Daily: 16 requests, 9 on rank 3 re-checks, 3 real gaps left pending."""
    from datetime import timedelta
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9987.TW')
    gap_day = (plan[0] - timedelta(days=1)).isoformat()   # last day of last month
    monkeypatch.setattr(job, 'expected_last_rows', lambda plan_, latest, read: {plan[1]: gap_day})
    monkeypatch.setattr(job, 'published_at', lambda day: now - 30 * 86400)
    seed(plan[0], [plan[0].isoformat()], now - 5400)       # complete, past its 1 h expiry: routine
    seed(plan[1], [plan[1].isoformat()], now - 8 * 86400)  # fetched after the close, lacks gap_day, expired
    for first in plan[2:]:
        seed(first, [first.isoformat()], now)
    served[f'{plan[1]:%Y%m}'] = [plan[1].isoformat(), gap_day]
    monkeypatch.setattr(job, 'MAX_REQUESTS', 1)
    result = job.run()
    assert calls == [f'{plan[1]:%Y%m}']
    assert result['repaired'] == 1 and result['pending'] == 0 and result['routine_due'] == 1
    assert result['repaired_by_priority'] == {'3': 1} and result['pending_by_priority'] == {}
    assert result['rebuild_unattempted'] == 0


def test_a_routine_recheck_overdue_twice_its_expiry_is_not_starved_by_gaps(monkeypatch):
    from datetime import timedelta
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9986.TW')
    gap_day = (plan[0] - timedelta(days=1)).isoformat()
    monkeypatch.setattr(job, 'expected_last_rows', lambda plan_, latest, read: {plan[1]: gap_day})
    monkeypatch.setattr(job, 'published_at', lambda day: now - 30 * 86400)
    seed(plan[0], [plan[0].isoformat()], now - 3 * 3600)   # routine, 3 h old: past twice its 1 h expiry
    seed(plan[1], [plan[1].isoformat()], now - 8 * 86400)  # a real gap
    for first in plan[2:]:
        seed(first, [first.isoformat()], now)
    served[f'{plan[0]:%Y%m}'] = [plan[0].isoformat()]
    monkeypatch.setattr(job, 'MAX_REQUESTS', 1)
    result = job.run()
    assert calls == [f'{plan[0]:%Y%m}']                     # ordinary order again
    assert result['pending'] == 1 and result['pending_by_priority'] == {'3': 1}


def test_one_timeout_is_retried_once_in_the_same_run(monkeypatch):
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9985.TW')
    for first in plan[1:]:
        seed(first, [first.isoformat()], now)
    served[f'{plan[0]:%Y%m}'] = [want]
    served[f'{plan[0]:%Y%m}:timeouts'] = 1
    result = job.run()
    assert calls == [f'{plan[0]:%Y%m}'] * 2
    assert result['failed'] == 0 and result['timeout_retries'] == 1 and result['pending'] == 0
    # Twice in a row: failed, as before.
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9984.TW')
    for first in plan[1:]:
        seed(first, [first.isoformat()], now)
    served[f'{plan[0]:%Y%m}'] = [want]
    served[f'{plan[0]:%Y%m}:timeouts'] = 2
    result = job.run()
    assert result['failed'] == 1 and result['failed_reasons'] == {'ReadTimeout': 1}


def test_a_timeout_retry_that_never_gets_its_turn_keeps_the_cooldown_and_fails(monkeypatch):
    from app.db import get
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9983.TW')
    for first in plan[1:]:
        seed(first, [first.isoformat()], now)
    served[f'{plan[0]:%Y%m}:timeouts'] = 1
    monkeypatch.setattr(job, 'MAX_REQUESTS', 1)
    result = job.run()
    assert calls == [f'{plan[0]:%Y%m}'] and result['timeout_retries'] == 0
    assert result['failed'] == 1 and result['failed_reasons'] == {'ReadTimeout': 1}
    assert get(f'official:month:TW:9983:{plan[0]:%Y%m}:failure')['until'] > now


def test_a_timeout_retry_goes_before_deferred_routine_rechecks(monkeypatch):
    from datetime import timedelta
    now, today, plan, want, served, calls, rebuilt, seed = _setup(monkeypatch, '9982.TW')
    gap_day = (plan[0] - timedelta(days=1)).isoformat()
    monkeypatch.setattr(job, 'expected_last_rows', lambda plan_, latest, read: {plan[1]: gap_day})
    monkeypatch.setattr(job, 'published_at', lambda day: now - 30 * 86400)
    seed(plan[0], [plan[0].isoformat()], now - 5400)       # routine, deferred
    seed(plan[1], [plan[1].isoformat()], now - 8 * 86400)  # a real gap
    for first in plan[2:]:
        seed(first, [first.isoformat()], now)
    served[f'{plan[1]:%Y%m}'] = [plan[1].isoformat(), gap_day]
    served[f'{plan[1]:%Y%m}:timeouts'] = 1
    served[f'{plan[0]:%Y%m}'] = [plan[0].isoformat()]
    monkeypatch.setattr(job, 'MAX_REQUESTS', 2)
    result = job.run()
    assert calls == [f'{plan[1]:%Y%m}'] * 2          # the retry, not the routine re-check
    assert result['repaired'] == 1 and result['failed'] == 0 and result['pending'] == 0
