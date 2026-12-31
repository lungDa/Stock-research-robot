from datetime import datetime, timedelta, timezone
import re
from pathlib import Path

from scripts import stability_report as sr

UTC = timezone.utc


def test_cron_times_cover_lists_ranges_steps_and_weekdays():
    start = datetime(2026, 12, 28, tzinfo=UTC)   # Monday
    week = start + timedelta(days=7)
    assert len(sr.cron_times('43 */2 * * *', start, week)) == 7 * 12
    assert len(sr.cron_times('41 6,8,10 * * 1-5', start, week)) == 15
    assert len(sr.cron_times('17 19 * * 6', start, week)) == 1
    assert len(sr.cron_times('7,17,27,37,47,57 * * * *', start, start + timedelta(hours=1))) == 6
    assert [t.day for t in sr.cron_times('23 14 1-20 * *', start, week)] == [1, 2, 3]


def test_every_cron_in_the_repository_is_understood():
    start = datetime(2026, 12, 28, tzinfo=UTC)
    for path in Path('.github/workflows').glob('*.yml'):
        for cron in sr.CRON_LINE.findall(path.read_text(encoding='utf-8')):
            assert sr.cron_times(cron, start, start + timedelta(days=7)), (path, cron)


def test_schedule_delays_match_one_run_per_cron_time():
    expected = [datetime(2026, 12, 30, h, 43, tzinfo=UTC) for h in (0, 2, 4)]
    created = [datetime(2026, 12, 30, 1, 40, tzinfo=UTC), datetime(2026, 12, 30, 1, 50, tzinfo=UTC)]
    delays, started = sr.schedule_delays(created, expected)
    assert started == 1 and [round(d) for d in delays] == [57]   # Two runs for one cron time count once.


def test_workflow_summary_success_rate_ignores_cancelled():
    start = datetime(2026, 12, 30, tzinfo=UTC)
    runs = [{'conclusion': 'success', 'event': 'schedule', 'created_at': '2026-12-30T00:50:00Z'},
            {'conclusion': 'failure', 'event': 'workflow_dispatch', 'created_at': '2026-12-30T03:00:00Z'},
            {'conclusion': 'cancelled', 'event': 'schedule', 'created_at': '2026-12-30T02:45:00Z'}]
    out = sr.workflow_summary(runs, [(start, ['43 */2 * * *'])], start, start + timedelta(days=1))
    assert out['success_rate'] == 0.5 and out['failures'] == 1
    assert out['schedule']['expected'] == 12 and out['schedule']['started'] == 2


def test_log_lines_and_summaries_keep_numbers_only():
    text = ('2026-12-31T07:07:18.2759065Z DB_LATENCY {"app_get_ms": 702.1, "round_trip_ms": 175.5, "state": "ok"}\n'
            '2026-12-31T08:07:18.1Z RENDER_HEALTH_RESULT {"schema": 1, "ok": true, "attempts": 1, "elapsed_ms": 300, "reason": "ok", "rss_mb": 210}\n')
    db = sr.db_latency(sr.parse_lines(sr.DB_LINE, text))
    assert db['samples'] == 1 and db['app_get_ms_by_day'] == {'2026-12-31': 702.1}
    health = sr.render_health(sr.parse_lines(sr.HEALTH_LINE, text))
    assert health['ok_rate'] == 1.0 and health['rss_mb'] == {'p50': 210, 'p95': 210, 'max': 210}
    md = sr.markdown({'from': 'a', 'to': 'b', 'workflows': {'x.yml': sr.workflow_summary([], [], datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC))},
                      'db_latency': db, 'render_health': health})
    assert 'x.yml' not in md and '30 天穩定紀錄' in md


def test_health_endpoint_reports_memory_and_the_check_keeps_it():
    from app.api import server
    from scripts import check_render_health as check
    rss = server._rss_mb()
    assert rss is None or 0 < rss < 100000
    line = check.result_line(True, {'attempts': 1, 'rss_mb': 210}, 0.3, 'ok')
    assert '"rss_mb": 210' in line


def test_schedule_history_counts_a_cron_only_from_when_it_was_added():
    start = datetime(2026, 12, 1, tzinfo=UTC)
    files = {'a': 'on: push\n', 'b': "on:\n  schedule:\n    - cron: '0 * * * *'\n"}
    def git(*args):
        if args[1] == 'log':
            return 'a\t2026-11-01T00:00:00+00:00\nb\t2026-12-10T00:00:00+00:00\n'
        return files[args[2].split(':')[0]]
    periods = sr.schedule_history('.github/workflows/x.yml', start, run=git)
    assert periods == [(start, []), (datetime(2026, 12, 10, tzinfo=UTC), ['0 * * * *'])]
    expected = sr.expected_times(periods, start, datetime(2026, 12, 11, tzinfo=UTC))
    assert len(expected) == 24


def test_late_runs_on_a_frequent_cron_show_in_the_gaps():
    expected = [datetime(2026, 12, 30, 0, m, tzinfo=UTC) for m in range(0, 60, 10)] + [datetime(2026, 12, 30, 1, 0, tzinfo=UTC)]
    created = [datetime(2026, 12, 30, 0, 1, tzinfo=UTC), datetime(2026, 12, 30, 1, 2, tzinfo=UTC)]
    offsets, started = sr.schedule_delays(created, expected)
    assert started == 2 and max(offsets) == 2.0          # Looks punctual against the nearest slot...
    assert sr.gaps(created) == [61.0]                     # ...the gap shows the hour without a run.
