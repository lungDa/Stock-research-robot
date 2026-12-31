import json
import subprocess

from jobs import backfill_loop as loop_mod


class FakeRunner:
    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []

    def __call__(self, cmd, env, capture_output, text, timeout):
        step = next(name for name, c in loop_mod.COMMANDS.items() if c == cmd)
        self.calls.append((step, env, timeout))
        item = self.script[step].pop(0) if self.script[step] else {'state': 'idle'}
        if item == 'timeout':
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.CompletedProcess(cmd, 0, stdout='log line\n' + json.dumps(item) + '\n', stderr='')


def clock_from(times):
    values = iter(times)
    return lambda: next(values)


def test_loops_until_no_progress_and_reserves_source_caps(monkeypatch):
    monkeypatch.delenv('BACKGROUND_SOURCE_CAPS', raising=False)
    runner = FakeRunner({
        'tw_financials': [{'state': 'limited', 'stop_reason': 'request_limit', 'official_requests': 4}] * 2
                         + [{'state': 'limited', 'stop_reason': 'source_quota', 'official_requests': 0}],
        'annual': [{'state': 'finished', 'annual_requests': 2}, {'state': 'finished', 'annual_requests': 0}],
    })
    summary = loop_mod.loop(['tw_financials', 'annual'], 600, runner, clock=lambda: 0)
    assert summary['tw_financials'] == {'batches': 3, 'requests': 8, 'stopped': 'reason:source_quota',
                                        'last_state': 'limited'}
    assert summary['annual']['batches'] == 2 and summary['annual']['stopped'] == 'no_requests'
    env = runner.calls[0][1]
    assert env['BACKGROUND_SOURCE_CAPS'] == 'mopsfin=36,finmind=240'
    assert env['MOPS_MARKET_BATCH'] == '1'


def test_stops_at_deadline_with_room_for_last_batch():
    runner = FakeRunner({'v264': [{'state': 'finished', 'requests': 2, 'advanced': True}] * 10})
    # deadline=100; after two batches remaining drops below MIN_REMAINING.
    summary = loop_mod.loop(['v264'], 100, runner, clock=clock_from([0, 0, 50, 85]))
    assert summary['v264']['batches'] == 2
    assert summary['v264']['stopped'] == 'deadline'
    # Timeout never exceeds the remaining budget.
    assert runner.calls[1][2] == 45


def test_timeout_busy_and_unparseable_output_stop_a_step():
    runner = FakeRunner({'cash_dividends': ['timeout'], 'annual': [{'state': 'busy'}]})
    summary = loop_mod.loop(['cash_dividends', 'annual'], 600, runner, clock=lambda: 0)
    assert summary['cash_dividends']['stopped'] == 'state:timeout'
    assert summary['annual']['stopped'] == 'state:busy'
    assert loop_mod.last_json("{'state': 'x'}") is None


def test_v264_without_cursor_progress_stops():
    ok, reason = loop_mod.keep_going('v264', {'state': 'cooldown', 'requests': 0, 'advanced': False})
    assert not ok


def test_main_is_best_effort(monkeypatch):
    monkeypatch.setattr(loop_mod, 'loop', lambda steps, seconds: {
        'annual': {'batches': 3, 'requests': 4, 'stopped': 'state:failed', 'last_state': 'failed'}})
    assert loop_mod.main(['annual']) == 0
    monkeypatch.setattr(loop_mod, 'loop', lambda steps, seconds: {
        'annual': {'batches': 1, 'requests': 0, 'stopped': 'state:failed', 'last_state': 'failed'}})
    assert loop_mod.main(['annual']) == 1


def test_background_cap_only_lowers(monkeypatch):
    from app.services.data_queue import background_cap
    monkeypatch.setenv('BACKGROUND_SOURCE_CAPS', 'mopsfin=36,finmind=900,bad,x=y')
    assert background_cap('mopsfin', 48) == 36
    assert background_cap('finmind', 100) == 100
    assert background_cap('twse_eps', 12) == 12


def test_background_cap_enforced_by_source_slot(monkeypatch):
    from app.services.data_queue import source_slot
    monkeypatch.setenv('BACKGROUND_SOURCE_CAPS', 'unit_test_source=2')
    assert [source_slot('unit_test_source', 48) for _ in range(3)] == [True, True, False]
    monkeypatch.delenv('BACKGROUND_SOURCE_CAPS')
    assert source_slot('unit_test_source', 48) is True


def test_tracked_turn_yields_to_market_when_all_tracked_feeds_cool_down():
    import time
    from app.db import put
    from jobs.refresh_tw_financials import tracked_feeds_due
    now = time.time()
    for field in ('eps', 'roe_pct'):
        put('mopsfin:feed:2330.TW:' + field, {'next_attempt': now + 3600})
    assert tracked_feeds_due(['2330.TW'], now) is False
    # A feed with no record yet is due; never hide tracked work.
    assert tracked_feeds_due(['2330.TW', '2317.TW'], now) is True
    assert tracked_feeds_due([], now) is False


def test_tracked_etf_or_invalid_symbol_does_not_claim_the_turn():
    import time
    from app.db import put
    from jobs.refresh_tw_financials import tracked_feeds_due
    now = time.time()
    put('quote:0050.TW', {'kind': 'ETF'})
    assert tracked_feeds_due(['0050.TW', 'AAPL'], now) is False


def test_background_cap_ignores_non_ascii_digits(monkeypatch):
    from app.services.data_queue import background_cap
    monkeypatch.setenv('BACKGROUND_SOURCE_CAPS', 'mopsfin=²,finmind=٣0')
    assert background_cap('mopsfin', 48) == 48
    assert background_cap('finmind', 80) == 80
