from datetime import datetime
from zoneinfo import ZoneInfo

from jobs import line_delivery_stats as stats

TPE = ZoneInfo('Asia/Taipei')


def at(day, hour, minute, second=0):
    return datetime.fromisoformat(day).replace(hour=hour, minute=minute, second=second, tzinfo=TPE).timestamp()


def outbox(*times, sent=True):
    return {'created_at': 0, 'messages': [{'sent': sent, 'retry_key': 'k', 'text': 'x',
                                          **({'accepted_at': t} if t is not None else {})} for t in times]}


def fake_store(outboxes, calendar_opened=('2026-12-30', '2026-12-31')):
    docs = {'recommendations:calendar:2026': {'opened': list(calendar_opened), 'closed': [], 'year': 2026}}
    written = {}
    def read(key, default=None):
        return written.get(key, docs.get(key, default))
    def read_prefix(prefix):
        return {k: v for k, v in outboxes.items() if k.startswith(prefix)}
    def write(key, value):
        written[key] = value
    return read, read_prefix, write, written


def test_last_acceptance_across_recipients_decides_and_two_minutes_is_on_time(monkeypatch):
    day = '2026-12-30'
    boxes = {
        f'recommendations:outbox:{day}:morning:u1': outbox(at(day, 11, 30, 40)),
        f'recommendations:outbox:{day}:morning:u2': outbox(at(day, 11, 31, 50)),
        f'four_rankings:outbox:{day}:morning:u1': outbox(at(day, 11, 33, 0)),
        f'watch_digest:outbox:{day}:u1': outbox(None),
        f'recommendations:outbox:{day}:evening:u1': outbox(at(day, 19, 31), sent=False),
    }
    read, read_prefix, write, written = fake_store(boxes)
    monkeypatch.setattr(stats, 'session', lambda d, r: str(d) in ('2026-12-30', '2026-12-31'))
    out = stats.run(datetime(2026, 12, 31, 10, 0, tzinfo=TPE), read_prefix=read_prefix, read=read, write=write)
    row = written[stats.HISTORY]['days'][day]
    assert row['top10_morning'] == {'state': 'on_time', 'delay_min': 1.8, 'recipients': 2}
    assert row['four_morning']['state'] == 'late' and row['four_morning']['delay_min'] == 3.0
    assert row['digest']['state'] == 'unknown'          # Sent before accepted_at existed.
    assert row['top10_evening']['state'] == 'partial'
    assert row['four_evening'] == {'state': 'missed'}
    assert out['checked_days'] == [day]                  # Today waits until 20:05.
    assert out['rate']['top10_morning'] == {'on_time_of_sent': 1.0, 'on_time_of_due': 1.0, 'samples': 1}
    assert out['rate']['four_evening'] == {'on_time_of_sent': None, 'on_time_of_due': 0.0, 'samples': 0}


def test_history_keeps_older_days_and_drops_past_ninety(monkeypatch):
    old = {'days': {'2026-09-01': {'top10_morning': {'state': 'late'}},
                    '2026-12-20': {'top10_morning': {'state': 'on_time', 'delay_min': 1.0}}}}
    read, read_prefix, write, written = fake_store({})
    written[stats.HISTORY] = old
    monkeypatch.setattr(stats, 'session', lambda d, r: False)   # Nothing due this week.
    out = stats.run(datetime(2026, 12, 31, 21, 0, tzinfo=TPE), read_prefix=read_prefix, read=read, write=write)
    assert list(written[stats.HISTORY]['days']) == ['2026-12-20'] and out['checked_days'] == []
    assert out['counts'] == {'top10_morning': {'on_time': 1}}


def test_unknown_calendar_is_not_counted_as_missed(monkeypatch):
    read, read_prefix, write, written = fake_store({})
    monkeypatch.setattr(stats, 'session', lambda d, r: None)
    assert stats.run(datetime(2026, 12, 31, 21, 0, tzinfo=TPE), read_prefix=read_prefix, read=read,
                     write=write)['checked_days'] == []


def test_deliver_stamps_the_acceptance_time(monkeypatch):
    from jobs import recommend
    saved = {}
    monkeypatch.setattr(recommend, 'get', lambda key: saved.get(key))
    monkeypatch.setattr(recommend, 'claim', lambda key, value: saved.setdefault(key, value) is value)
    monkeypatch.setattr(recommend, 'push', lambda user, text, retry_key: {'delivery_status': 'api_accepted_only'})
    monkeypatch.setattr(recommend.time, 'time', lambda: 1_000.0)
    recommend.deliver('u1', 'k', ['hello'], False, 100, save_state=lambda key, state: saved.__setitem__(key, state))
    assert saved['k']['messages'][0]['accepted_at'] == 1_000.0 and saved['k']['messages'][0]['sent'] is True


def test_no_outbox_is_not_due_when_the_run_finished_without_subscribers(monkeypatch):
    from app.services.ranking_diagnostics import github_completed_key
    day = '2026-12-30'
    read, read_prefix, write, written = fake_store({})
    written[github_completed_key('morning', day)] = {'outcome': 'no_subscribers'}
    written[github_completed_key('evening', day)] = {'outcome': 'top10_api_accepted'}
    monkeypatch.setattr(stats, 'session', lambda d, r: str(d) == day)
    stats.run(datetime(2026, 12, 30, 20, 10, tzinfo=TPE), read_prefix=read_prefix, read=read, write=write)
    row = written[stats.HISTORY]['days'][day]
    assert row['top10_morning'] == row['four_morning'] == {'state': 'not_due'}
    assert row['top10_evening'] == {'state': 'missed'}
    assert row['digest'] == {'state': 'no_outbox'}       # An empty watchlist sends nothing either.


def test_a_409_re_acceptance_has_no_known_time(monkeypatch):
    from jobs import recommend
    saved = {}
    monkeypatch.setattr(recommend, 'get', lambda key: saved.get(key))
    monkeypatch.setattr(recommend, 'claim', lambda key, value: saved.setdefault(key, value) is value)
    monkeypatch.setattr(recommend, 'push', lambda user, text, retry_key: {'http_status': 409, 'delivery_status': 'api_accepted_only'})
    recommend.deliver('u1', 'k', ['hello'], False, 100, save_state=lambda key, state: saved.__setitem__(key, state))
    entry = saved['k']['messages'][0]
    assert entry['accepted_at'] is None and entry['sent'] is True
    assert stats.judge([saved['k']], datetime(2026, 12, 30, 11, 30, tzinfo=TPE))['state'] == 'unknown'


def test_more_than_a_minute_early_is_early_and_not_on_time():
    day = '2026-12-31'
    top10 = datetime(2026, 12, 31, 19, 30, tzinfo=TPE)
    assert stats.judge([outbox(at(day, 19, 28, 0))], top10) == {'state': 'early', 'delay_min': -2.0, 'recipients': 1}
    assert stats.judge([outbox(at(day, 19, 29, 30))], top10)['state'] == 'on_time'
    counts, rate = stats.summarize({day: {'top10_evening': {'state': 'early'}}, '2026-12-30': {'top10_evening': {'state': 'on_time'}}})
    assert rate['top10_evening'] == {'on_time_of_sent': 0.5, 'on_time_of_due': 0.5, 'samples': 2}


def test_the_digest_is_on_time_from_18_17_to_19_02(monkeypatch):
    day = '2026-12-31'
    for when, state in (((18, 41, 12), 'on_time'), ((18, 10, 0), 'early'), ((19, 3, 0), 'late')):
        boxes = {f'watch_digest:outbox:{day}:u1': outbox(at(day, *when))}
        read, read_prefix, write, written = fake_store(boxes)
        monkeypatch.setattr(stats, 'session', lambda d, r: str(d) == day)
        stats.run(datetime(2026, 12, 31, 20, 10, tzinfo=TPE), read_prefix=read_prefix, read=read, write=write)
        assert written[stats.HISTORY]['days'][day]['digest']['state'] == state, when
