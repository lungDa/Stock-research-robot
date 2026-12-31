from jobs import refresh_defensive_inputs as job


def test_input_refresh_attempts_all_sources_and_keeps_errors_separate(monkeypatch):
    calls = []

    def failed_fred():
        calls.append('fred')
        raise RuntimeError('upstream secret')

    def twse():
        calls.append('twse')
        return {'state': 'partial', 'observed': 2}

    def adjusted(symbols):
        calls.append(symbols)
        return {'state': 'not_configured'}

    monkeypatch.setattr(job.refresh_defensive_indices, 'run', failed_fred)
    monkeypatch.setattr(job.refresh_defensive_tw_indices, 'run', twse)
    monkeypatch.setattr(job.refresh_defensive_history, 'run', adjusted)
    from app.db import get

    report = job.run()
    assert get('defensive:input_refresh:status') == report
    result = report['sources']
    assert calls == ['fred', 'twse', ['2330.TW']]
    assert result == {
        'us_indices': {'state': 'failed', 'error_type': 'RuntimeError'},
        'tw_indices': {'state': 'partial', 'observed': 2},
        'tsmc_adjusted': {'state': 'not_configured'},
    }


def test_universe_backfill_preserves_first_unprocessed_symbol_on_budget_stop(monkeypatch):
    from datetime import datetime
    from app.db import get, put
    from app.services.freshness import TAIPEI
    from jobs import refresh_defensive_universe as universe

    now = datetime(2026, 11, 24, 19, tzinfo=TAIPEI)
    put('v26:universe:verified_symbols', {'at': now.timestamp(), 'verified': True,
        'symbols': ['2330.TW', '2303.TW', '2317.TW', '6488.TWO']})
    batches = []

    def refresh(batch):
        batches.append(batch)
        if len(batches) == 1:
            return {'state': 'partial', 'symbols': {
                '2303.TW': {'state': 'updated'}, '2317.TW': {'state': 'budget'}}}
        return {'state': 'finished', 'symbols': {symbol: {'state': 'cached'} for symbol in batch}}

    monkeypatch.setattr(universe.refresh_defensive_history, 'run', refresh)
    assert universe.run(now)['advanced'] == 1
    assert get(universe.CURSOR)['last_symbol'] == '2303.TW'
    assert universe.run(now)['advanced'] == 2
    assert universe.run(now)['advanced'] == 2
    assert batches == [['2303.TW', '2317.TW'], ['2317.TW', '6488.TWO'], ['2303.TW', '2317.TW']]


def _universe(now, symbols):
    from app.db import put
    put('v26:universe:verified_symbols', {'at': now.timestamp(), 'verified': True, 'symbols': symbols})


def test_failed_symbol_is_retried_after_six_hours_next_to_one_new_symbol(monkeypatch):
    from datetime import datetime, timedelta
    from app.db import get
    from app.services.freshness import TAIPEI
    from jobs import refresh_defensive_universe as universe

    now = datetime(2026, 12, 24, 8, tzinfo=TAIPEI)
    _universe(now, ['1210.TW', '1213.TW', '1215.TW', '1216.TW', '1217.TW'])
    batches, outcome = [], {'1210.TW': 'failed'}

    def refresh(batch):
        batches.append(batch)
        return {'state': 'partial', 'symbols': {s: {'state': outcome.get(s, 'updated')} for s in batch}}

    monkeypatch.setattr(universe.refresh_defensive_history, 'run', refresh)
    out = universe.run(now)
    assert batches[-1] == ['1210.TW', '1213.TW'] and out['retry_queue'] == 1 and out['retried'] is None
    assert get(universe.CURSOR)['last_symbol'] == '1213.TW'
    # Not yet due: two new symbols.
    universe.run(now + timedelta(hours=1))
    assert batches[-1] == ['1215.TW', '1216.TW']
    # Due: one new symbol, then the retry; the cursor moves only over the new one.
    outcome['1210.TW'] = 'updated'
    out = universe.run(now + timedelta(hours=6))
    assert batches[-1] == ['1217.TW', '1210.TW'] and out['retried'] == '1210.TW'
    assert get(universe.CURSOR)['last_symbol'] == '1217.TW'
    assert out['retry_queue'] == 0 and get(universe.RETRY)['symbols'] == {}


def test_retry_still_cooling_waits_another_six_hours_and_budget_keeps_it(monkeypatch):
    from datetime import datetime, timedelta
    from app.db import get, put
    from app.services.freshness import TAIPEI
    from jobs import refresh_defensive_universe as universe

    now = datetime(2026, 12, 24, 8, tzinfo=TAIPEI)
    _universe(now, ['1213.TW', '1215.TW', '1216.TW', '1217.TW'])
    put(universe.CURSOR, {'last_symbol': '1213.TW'})
    put(universe.RETRY, {'symbols': {'1213.TW': {'since': 1.0, 'tried': 1.0}}})
    batches, outcome = [], {'1213.TW': 'cooldown'}

    def refresh(batch):
        batches.append(batch)
        return {'state': 'partial', 'symbols': {s: {'state': outcome.get(s, 'updated')} for s in batch}}

    monkeypatch.setattr(universe.refresh_defensive_history, 'run', refresh)
    universe.run(now)
    assert batches[-1] == ['1215.TW', '1213.TW']
    tried = get(universe.RETRY)['symbols']['1213.TW']['tried']
    assert tried == now.timestamp()
    universe.run(now + timedelta(hours=5))
    assert batches[-1] == ['1216.TW', '1217.TW']
    # A budget stop leaves the retry entry as it was.
    outcome['1213.TW'] = 'budget'
    universe.run(now + timedelta(hours=7))
    assert batches[-1] == ['1215.TW', '1213.TW']  # Lap wrapped: first symbol again.
    assert get(universe.RETRY)['symbols']['1213.TW']['tried'] == tried


def test_retry_queue_drops_symbols_that_left_the_universe(monkeypatch):
    from datetime import datetime
    from app.db import put
    from app.services.freshness import TAIPEI
    from jobs import refresh_defensive_universe as universe

    now = datetime(2026, 12, 24, 8, tzinfo=TAIPEI)
    _universe(now, ['1215.TW', '1216.TW'])
    put(universe.RETRY, {'symbols': {'9999.TW': {'since': 1.0, 'tried': 1.0}}})
    batches = []
    monkeypatch.setattr(universe.refresh_defensive_history, 'run',
                        lambda b: batches.append(b) or {'state': 'finished', 'symbols': {s: {'state': 'updated'} for s in b}})
    out = universe.run(now)
    assert batches == [['1215.TW', '1216.TW']] and out['retried'] is None
    from app.db import get
    assert get(universe.RETRY)['symbols'] == {} and out['retry_queue'] == 0


def test_new_symbols_passed_while_cooling_join_the_queue_and_backfilling_rotates(monkeypatch):
    from datetime import datetime, timedelta
    from app.db import get, put
    from app.services.freshness import TAIPEI
    from jobs import refresh_defensive_universe as universe

    now = datetime(2026, 12, 24, 8, tzinfo=TAIPEI)
    _universe(now, ['1210.TW', '1213.TW', '1215.TW', '1216.TW', '1217.TW'])
    put(universe.RETRY, {'symbols': {}})
    batches, outcome = [], {'1210.TW': 'cooldown', '1213.TW': 'cooldown'}

    def refresh(batch):
        batches.append(batch)
        return {'state': 'partial', 'symbols': {s: {'state': outcome.get(s, 'updated')} for s in batch}}

    monkeypatch.setattr(universe.refresh_defensive_history, 'run', refresh)
    universe.run(now)   # Shared cool-down: both pass the cursor and both are queued.
    assert set(get(universe.RETRY)['symbols']) == {'1210.TW', '1213.TW'}
    outcome.update({'1210.TW': 'backfilling', '1213.TW': 'backfilling'})
    universe.run(now + timedelta(hours=6))
    assert batches[-1] == ['1215.TW', '1210.TW']
    universe.run(now + timedelta(hours=6, minutes=30))
    assert batches[-1] == ['1216.TW', '1213.TW']   # One retry per run: 1213 is next.
    # Both did work without finishing: they rotate instead of taking every run's retry slot.
    universe.run(now + timedelta(hours=7))
    assert batches[-1] == ['1217.TW']   # End of the lap; no retry is due.
    universe.run(now + timedelta(hours=12))
    assert batches[-1][1] == '1210.TW'


def test_seed_keeps_every_missing_symbol(monkeypatch):
    from datetime import datetime
    from app.db import get, put
    from app.services.freshness import TAIPEI
    from jobs import refresh_defensive_universe as universe

    now = datetime(2026, 12, 24, 8, tzinfo=TAIPEI)
    symbols = [f'{1100 + i}.TW' for i in range(120)]
    _universe(now, symbols)
    put(universe.CURSOR, {'last_symbol': symbols[109]})
    monkeypatch.setattr(universe.refresh_defensive_history, 'run',
                        lambda b: {'state': 'partial', 'symbols': {s: {'state': 'failed'} for s in b}})
    universe.run(now)
    assert len(get(universe.RETRY)['symbols']) == 111   # 110 seeded + the new failed symbol.


def test_first_run_seeds_the_queue_from_passed_symbols_without_adjusted_history(monkeypatch):
    from datetime import datetime
    from app.db import get, put
    from app.services.freshness import TAIPEI
    from jobs import refresh_defensive_universe as universe

    now = datetime(2026, 12, 24, 8, tzinfo=TAIPEI)
    _universe(now, ['1210.TW', '1213.TW', '1215.TW', '1216.TW', '1219.TW', '1220.TW'])
    put(universe.CURSOR, {'last_symbol': '1219.TW'})
    for symbol in ('1215.TW', '1219.TW'):
        put(universe.refresh_defensive_history.PREFIX + symbol, {'as_of': '2026-12-23'})
    batches = []
    monkeypatch.setattr(universe.refresh_defensive_history, 'run',
                        lambda b: batches.append(b) or {'state': 'partial', 'symbols': {s: {'state': 'failed'} for s in b}})
    out = universe.run(now)
    # 1210, 1213, 1216 had failed earlier in this lap: the oldest goes first, next to 1220.
    assert batches == [['1220.TW', '1210.TW']] and out['retried'] == '1210.TW'
    assert set(get(universe.RETRY)['symbols']) == {'1210.TW', '1213.TW', '1216.TW', '1220.TW'}
    assert out['retry_queue'] == 4


def test_first_place_alternates_only_after_the_first_side_got_a_turn(monkeypatch):
    from datetime import datetime, timedelta
    from app.db import get, put
    from app.services.freshness import TAIPEI
    from jobs import refresh_defensive_universe as universe

    now = datetime(2026, 12, 24, 8, tzinfo=TAIPEI)
    _universe(now, ['1213.TW', '1215.TW', '1216.TW', '1217.TW'])
    put(universe.CURSOR, {'last_symbol': '1213.TW'})
    put(universe.RETRY, {'symbols': {'1213.TW': {'since': 1.0, 'tried': 1.0}}})
    batches, budget = [], {'left': 1}

    def refresh(batch):   # One request a day: the first symbol takes it, the rest get 'budget'.
        batches.append(batch)
        out = {}
        for s in batch:
            if budget['left']:
                budget['left'] -= 1
                out[s] = {'state': 'failed'}
            else:
                out[s] = {'state': 'budget'}
                break
        return {'state': 'partial', 'symbols': out}

    monkeypatch.setattr(universe.refresh_defensive_history, 'run', refresh)
    universe.run(now)                                   # Fresh first; it got the turn.
    assert batches[-1] == ['1215.TW', '1213.TW'] and get(universe.RETRY)['first'] == 'retry'
    universe.run(now + timedelta(minutes=30))           # No budget left: the order is kept.
    assert batches[-1][0] == '1213.TW' and get(universe.RETRY)['first'] == 'retry'
    budget['left'] = 1
    universe.run(now + timedelta(hours=1))              # Retry first gets its turn.
    assert batches[-1] == ['1213.TW', '1216.TW'] and 'first' not in get(universe.RETRY)
    budget['left'] = 1
    universe.run(now + timedelta(hours=8))              # Fresh first again.
    assert batches[-1][0] == '1216.TW' and len(batches[-1]) == 2   # Fresh first again (oldest retry next).


def test_event_mismatch_says_which_check_failed_without_prices():
    import pytest
    from app.providers.corporate_actions import EventMismatch, adjust, FEEDS
    rows = [{'date': '2026-07-01', 'close': 50.0}, {'date': '2026-07-03', 'close': 48.0}]
    def feeds(events):
        ok = {'status': 'ok', 'coverage_windows': [{'start': '2026-07-01', 'end': '2026-07-03'}], 'events': []}
        out = {f: dict(ok) for f in FEEDS}
        out['TaiwanStockDividendResult'] = {**ok, 'events': events}
        return out
    with pytest.raises(EventMismatch) as info:
        adjust(rows, feeds([{'date': '2026-07-02', 'before': 50, 'after': 48, 'feed': 'TaiwanStockDividendResult'}]), '1305.TW')
    assert str(info.value) == '事件日期／前收盤價無法與日線核對'
    assert info.value.detail == {'check': 'event_day_missing', 'feed': 'TaiwanStockDividendResult', 'event_date': '2026-07-02'}
    with pytest.raises(EventMismatch) as info:
        adjust(rows, feeds([{'date': '2026-07-03', 'before': 51, 'after': 49, 'feed': 'TaiwanStockDividendResult'}]), '1305.TW')
    assert info.value.detail == {'check': 'previous_close_mismatch', 'feed': 'TaiwanStockDividendResult',
                                 'event_date': '2026-07-03', 'previous_row_date': '2026-07-01', 'gap_bps': -196}


def test_a_symbol_that_spent_requests_before_the_cap_had_its_turn(monkeypatch):
    from datetime import datetime
    from app.db import get, put
    from app.services.freshness import TAIPEI
    from jobs import refresh_defensive_universe as universe

    now = datetime(2026, 12, 24, 8, tzinfo=TAIPEI)
    _universe(now, ['1213.TW', '1215.TW', '1216.TW'])
    put(universe.CURSOR, {'last_symbol': '1213.TW'})
    put(universe.RETRY, {'symbols': {'1213.TW': {'since': 1.0, 'tried': 1.0}}})
    batches = []

    def refresh(batch):   # The first symbol spends 3 requests, then the day's cap stops the call.
        batches.append(batch)
        return {'state': 'partial', 'symbols': {batch[0]: {'state': 'budget', 'requests': 3}}}

    monkeypatch.setattr(universe.refresh_defensive_history, 'run', refresh)
    universe.run(now)
    assert batches[-1] == ['1215.TW', '1213.TW'] and get(universe.RETRY)['first'] == 'retry'
    universe.run(now)
    assert batches[-1][0] == '1213.TW' and 'first' not in get(universe.RETRY)


def test_event_on_a_typhoon_closure_moves_to_the_next_session_only_when_verified():
    import pytest
    from app.providers.corporate_actions import EventMismatch, adjust, FEEDS
    def feeds(events, start='2024-07-22', end='2024-07-29'):
        ok = {'status': 'ok', 'coverage_windows': [{'start': start, 'end': end}], 'events': []}
        out = {f: dict(ok) for f in FEEDS}
        out['TaiwanStockDividendResult'] = {**ok, 'events': events}
        return out
    # 2024-07-24/25 closed (Typhoon Gaemi); 07-26 the next session.
    rows = [{'date': d, 'close': c} for d, c in
            [('2024-07-22', 50.0), ('2024-07-23', 50.0), ('2024-07-26', 48.5), ('2024-07-29', 48.0)]]
    event = {'date': '2024-07-25', 'before': 50, 'after': 48, 'feed': 'TaiwanStockDividendResult'}
    adjusted, events = adjust(rows, feeds([event]), '1308.TW')
    assert events[0]['date'] == '2024-07-26' and events[0]['moved_from'] == '2024-07-25'
    factors = [r['adjustment_factor'] for r in adjusted]
    assert factors[:2] == [pytest.approx(.96)] * 2 and factors[2:] == [1, 1]
    # The previous-close check still runs after the move.
    with pytest.raises(EventMismatch) as info:
        adjust(rows, feeds([{**event, 'before': 52}]), '1308.TW')
    assert info.value.detail['check'] == 'previous_close_mismatch'
    # A missing day that is not a verified closure still fails closed.
    plain = [{'date': d, 'close': 50.0} for d in ('2026-07-01', '2026-07-03')]
    with pytest.raises(EventMismatch) as info:
        adjust(plain, feeds([{**event, 'date': '2026-07-02'}], '2026-07-01', '2026-07-03'), '1308.TW')
    assert info.value.detail['check'] == 'event_day_missing'
    # A trading weekday between the closure and the next row (a gap in the rows) does not move.
    gap = [r for r in rows if r['date'] != '2024-07-26']
    with pytest.raises(EventMismatch):
        adjust(gap, feeds([event]), '1308.TW')
    # A row on a closed day is suspect: the event is not moved onto it.
    odd = rows[:2] + [{'date': '2024-07-25', 'close': 48.5}] + rows[2:]
    with pytest.raises(EventMismatch):
        adjust(odd, feeds([{**event, 'date': '2024-07-24'}]), '1308.TW')
    # Events on both closure days would land on one session: a conflict.
    with pytest.raises(ValueError, match='衝突'):
        adjust(rows, feeds([{**event, 'date': '2024-07-24'}, event]), '1308.TW')
    # A second event already on the target session is a conflict, never applied twice.
    with pytest.raises(ValueError, match='衝突'):
        adjust(rows, feeds([event, {**event, 'date': '2024-07-26', 'before': 50, 'after': 49}]), '1308.TW')


def test_verified_typhoon_closures_are_not_sessions():
    from datetime import date
    from app.services.trading_calendar import session
    row = {'year': 2024, 'closed': [], 'opened': []}
    read = lambda key, default=None: row if key == 'recommendations:calendar:2024' else default
    assert session(date(2024, 7, 25), read) is False and session(date(2024, 7, 26), read) is True
    overrides = {'2024-07-25': True}
    read2 = lambda key, default=None: overrides if key == 'recommendations:session_overrides' else read(key, default)
    assert session(date(2024, 7, 25), read2) is True   # an explicit override still wins


def test_contract_failure_waits_for_new_rules_or_a_week_and_backlog_gets_two_retry_runs(monkeypatch):
    from datetime import datetime, timedelta
    from app.db import get, put
    from app.services.freshness import TAIPEI
    from jobs import refresh_defensive_universe as universe

    now = datetime(2026, 12, 30, 8, tzinfo=TAIPEI)
    symbols = [f'{1300 + i}.TW' for i in range(12)]
    _universe(now, symbols)
    put(universe.CURSOR, {'last_symbol': '1305.TW'})
    old = now.timestamp() - 86400
    # 1300: contract failure under the current rules; 1301: under older rules; 1302-1304: transient.
    put(universe.RETRY, {'symbols': {
        '1300.TW': {'since': old, 'tried': old, 'rules': universe.RULES},
        '1301.TW': {'since': old, 'tried': old - 1, 'rules': 'older'},
        '1302.TW': {'since': old, 'tried': old},
        '1303.TW': {'since': old, 'tried': old + 1},
        '1304.TW': {'since': old, 'tried': old + 2}}})
    batches, outcome = [], {}

    def refresh(batch):
        batches.append(batch)
        return {'state': 'partial', 'symbols': {
            s: ({'state': 'failed', 'error_code': 'contract'} if outcome.get(s) == 'contract'
                else {'state': outcome.get(s, 'updated')}) for s in batch}}

    monkeypatch.setattr(universe.refresh_defensive_history, 'run', refresh)
    outcome['1301.TW'] = 'contract'
    out = universe.run(now)                     # turn 1: one new + the oldest due retry
    assert batches[-1] == ['1306.TW', '1301.TW'] and out['retry_due'] == 4   # 1300 waits
    assert get(universe.RETRY)['symbols']['1301.TW']['rules'] == universe.RULES
    universe.run(now + timedelta(minutes=1))   # turn 2
    assert batches[-1] == ['1307.TW', '1302.TW']
    out = universe.run(now + timedelta(minutes=2))   # turn 0 with 2 due: below the backlog
    assert batches[-1] == ['1308.TW', '1303.TW'] and 'retried_extra' not in out
    assert out['contract_waiting'] == 2 and out['retry_queue'] == 3
    # A week later the contract failures are due again; with 4 due, turn 0 spends both slots.
    later = now + timedelta(days=8)
    _universe(later, symbols)
    put(universe.RETRY, {**get(universe.RETRY), 'symbols': {
        **get(universe.RETRY)['symbols'], '1310.TW': {'since': old, 'tried': old},
        '1311.TW': {'since': old, 'tried': old}}, 'turn': 2})
    out = universe.run(later)
    assert len(batches[-1]) == 2 and out['retried_extra'] and all(s in ('1300.TW', '1301.TW', '1304.TW', '1310.TW', '1311.TW')
                                                                   for s in batches[-1])


def test_a_waiting_contract_failure_is_not_taken_as_a_new_symbol_when_the_lap_wraps(monkeypatch):
    from datetime import datetime
    from app.db import get, put
    from app.services.freshness import TAIPEI
    from jobs import refresh_defensive_universe as universe

    now = datetime(2026, 12, 30, 8, tzinfo=TAIPEI)
    _universe(now, ['1300.TW', '1301.TW', '1302.TW'])
    put(universe.CURSOR, {'last_symbol': '1302.TW'})    # lap wraps to the first symbol
    put(universe.RETRY, {'symbols': {'1300.TW': {'since': 1.0, 'tried': now.timestamp() - 3600,
                                                 'rules': universe.RULES}}})
    batches = []
    def refresh(batch):
        batches.append(batch)
        return {'state': 'finished', 'symbols': {s: {'state': 'updated'} for s in batch}}
    monkeypatch.setattr(universe.refresh_defensive_history, 'run', refresh)
    universe.run(now)
    assert batches[-1] == ['1301.TW', '1302.TW']
    assert get(universe.RETRY)['symbols']['1300.TW']['rules'] == universe.RULES


MORNING = __import__('datetime').datetime(2026, 12, 31, 10, 0, tzinfo=__import__('zoneinfo').ZoneInfo('Asia/Taipei'))


def _many_setup(monkeypatch, outcomes, spent_per_batch=3):
    from jobs import refresh_defensive_universe as universe
    import app.db as db
    calls, used = [], {'n': 0}
    def fake_run(now=None):
        calls.append(now)
        used['n'] += spent_per_batch
        return outcomes[min(len(calls), len(outcomes)) - 1]
    monkeypatch.setattr(universe, 'run', fake_run)
    monkeypatch.setattr(db, 'budget_used', lambda key: used['n'])
    return universe, calls


def _batch(*states, state='partial'):
    return {'state': state, 'universe': 2001, 'retry_queue': 18, 'retry_due': 18, 'contract_waiting': 2,
            'batch': {'state': state, 'symbols': {f'{1100 + i}.TW': {'state': s} for i, s in enumerate(states)}}}


def test_run_many_repeats_batches_until_the_time_is_used(monkeypatch):
    universe, calls = _many_setup(monkeypatch, [_batch('updated', 'failed')])
    ticks = iter(range(0, 10_000, 45))     # Each batch takes 45 s.
    out = universe.run_many(MORNING, seconds=240, clock=lambda: next(ticks))
    # Deadline 240; a batch starts only with 130 s left: at 45 and 90, not at 135 (105 left).
    assert out['run']['stop'] == 'time' and out['run']['batches'] == len(calls) == 2
    assert out['run']['counts'] == {'requests': 6, 'updated': 2, 'failed': 2}
    assert out['run']['retry_queue'] == 18


def test_run_many_stops_on_budget_busy_and_shared_cooldown(monkeypatch):
    for outcome, stop in ((_batch('updated', 'budget'), 'budget'), ({'state': 'busy'}, 'busy'),
                          ({'state': 'idle', 'universe': 3, 'retry_queue': 0}, 'idle')):
        universe, calls = _many_setup(monkeypatch, [outcome])
        out = universe.run_many(MORNING, seconds=10_000, clock=lambda: 0)
        assert out['run']['stop'] == stop and len(calls) == 1
    universe, calls = _many_setup(monkeypatch, [_batch('cooldown', 'cooldown')], spent_per_batch=0)
    assert universe.run_many(MORNING, seconds=10_000, clock=lambda: 0)['run']['stop'] == 'cooldown' and len(calls) == 1


def test_run_many_keeps_going_over_cached_symbols_but_has_a_hard_cap(monkeypatch):
    universe, calls = _many_setup(monkeypatch, [_batch('cached', 'cached', state='finished')], spent_per_batch=0)
    out = universe.run_many(MORNING, seconds=10_000, clock=lambda: 0)
    assert out['run']['stop'] == 'max_batches' and len(calls) == universe.MAX_BATCHES


def test_workflow_gives_the_batches_room():
    import re
    from pathlib import Path
    from jobs import refresh_defensive_universe as universe
    text = Path('.github/workflows/defensive-history.yml').read_text(encoding='utf-8')
    job = int(re.search(r'\n    timeout-minutes: (\d+)', text).group(1))
    step = text.split('jobs.refresh_defensive_universe')[0].rsplit('- name:', 1)[1]
    step_minutes = int(re.search(r'timeout-minutes: (\d+)', step).group(1))
    # The last batch starts with BATCH_ROOM left, so the loop ends by SECONDS; 2 min for setup.
    assert step_minutes * 60 >= universe.SECONDS + 120
    others = sum(int(x) for x in re.findall(r'\n        timeout-minutes: (\d+)', text)) - step_minutes
    assert job >= step_minutes + others + 3   # install and the benchmark step have no own timeout


def test_run_many_runs_one_batch_while_daily_and_data_refresh_usually_run(monkeypatch):
    from datetime import timedelta
    universe, calls = _many_setup(monkeypatch, [_batch('updated', 'updated')])
    out = universe.run_many(MORNING.replace(hour=18, minute=20), seconds=10_000, clock=lambda: 0)
    assert out['run']['stop'] == 'quiet_hours' and len(calls) == 1
    universe, calls = _many_setup(monkeypatch, [_batch('updated', 'updated')])
    out = universe.run_many(MORNING.replace(hour=20, minute=30), seconds=10_000, clock=lambda: 0)
    assert out['run']['stop'] == 'max_batches'


def test_run_many_counts_requests_on_both_days_across_midnight(monkeypatch):
    from datetime import timedelta
    from jobs import refresh_defensive_universe as universe
    import app.db as db
    late = MORNING.replace(hour=23, minute=59, second=30)
    clock = {'now': late}
    used = {}
    def fake_run(now=None):
        used['defensive_history:2026-12-31'] = used.get('defensive_history:2026-12-31', 0) + 1
        clock['now'] = clock['now'] + timedelta(minutes=1)
        used['defensive_history:2027-01-01'] = used.get('defensive_history:2027-01-01', 0) + 2
        return _batch('cooldown', 'updated')
    monkeypatch.setattr(universe, 'run', fake_run)
    monkeypatch.setattr(universe, 'local_now', lambda: clock['now'])
    monkeypatch.setattr(db, 'budget_used', lambda key: used.get(key, 0))
    ticks = iter([0, 0, 200])
    out = universe.run_many(seconds=240, clock=lambda: next(ticks))
    assert out['run']['counts']['requests'] == 3 and out['run']['stop'] == 'time'
