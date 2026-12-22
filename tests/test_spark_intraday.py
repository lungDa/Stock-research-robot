from contextlib import contextmanager
from datetime import date, datetime, timedelta

from app.day_trader import intraday as minute
from jobs import spark_intraday as job
from app.services.freshness import TAIPEI


def bars(day='2026-12-15', count=270, *, close=101.0):
    start = datetime.fromisoformat(day + 'T09:01:00+08:00')
    out = []
    for i in range(count):
        at = start + timedelta(minutes=i)
        price = 100.0 + (i % 5) * 0.1
        last = close if i == count - 1 else price
        out.append({'time': at.isoformat(), 'open': price, 'high': max(price + 0.5, last), 'low': price - 0.5,
                    'close': last, 'volume_raw': 10})
    return out


def test_summary_and_score_from_full_session():
    s = minute.summarize(bars(), '2026-12-15')
    assert s['bars'] == 270 and s['last'].startswith('2026-12-15T13:30')
    assert minute.verified(s, '2026-12-15', 101.0)
    value, checks = minute.score(s)
    assert [c['metric'] for c in checks] == ['close_vwap', 'close_position', 'range_pct', 'late_strength']
    assert 0 <= value <= 100 and all(type(c['passed']) is bool for c in checks)


def test_incomplete_or_other_day_bars_are_rejected():
    assert minute.summarize(bars(count=200), '2026-12-15') is None
    assert minute.summarize(bars('2026-12-14'), '2026-12-15') is None
    broken = bars()
    broken[5] = {**broken[5], 'volume_raw': -1}
    assert minute.summarize(broken, '2026-12-15') is None


def test_verification_needs_official_close_and_date():
    s = minute.summarize(bars(), '2026-12-15')
    assert not minute.verified(s, '2026-12-15', 101.5)
    assert not minute.verified(s, '2026-12-14', 101.0)
    assert not minute.verified({**s, 'source': 'other'}, '2026-12-15', 101.0)
    assert not minute.verified(s, '2026-12-15', None)


def test_session_date_only_same_day_after_close():
    open_day = lambda d: True
    assert job.session_date(datetime(2026, 12, 15, 13, 0, tzinfo=TAIPEI), is_session=open_day) is None
    assert job.session_date(datetime(2026, 12, 15, 13, 50, tzinfo=TAIPEI), is_session=open_day) == date(2026, 12, 15)
    assert job.session_date(datetime(2026, 12, 15, 15, 0, tzinfo=TAIPEI), is_session=lambda d: False) is None


def test_close_must_be_the_1330_auction_and_equal_official():
    s = minute.summarize(bars(), '2026-12-15')
    assert not minute.verified(s, '2026-12-15', 101.01)          # one tick off
    assert minute.summarize(bars()[:-1], '2026-12-15') is None   # ends 13:29
    no_midday = [b for b in bars() if not '12:55' <= b['time'][11:16] <= '13:00']
    assert minute.summarize(no_midday, '2026-12-15') is None
    assert not minute.complete({**s, 'last': '2026-12-15T13:29:00+08:00'}, '2026-12-15')
    assert not minute.complete({**s, 'vwap': 999.0}, '2026-12-15')


class FakeSession:
    def __init__(self, settings, log_dir=None):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def kline(self, symbol, period, start, end):
        self.calls.append((symbol, period, start, end))
        return (bars(start.isoformat()) if symbol == '2330.TW' else bars(start.isoformat(), 100)), 0


def ctx(stored, reserved):
    return {'get_many': lambda keys: {k: stored[k] for k in keys if k in stored},
            'put_many': lambda docs: stored.update(docs),
            'reserve': lambda key, cap: reserved.append((key, cap)) or True,
            'is_session': lambda d: True,
            'now': lambda: datetime(2026, 12, 15, 14, 0, tzinfo=TAIPEI)}


def test_run_stores_only_complete_summaries_and_prints_no_symbols(monkeypatch):
    _fake_spark(monkeypatch)
    stored, reserved = {}, []
    result = job.run({}, ctx=ctx(stored, reserved), session_factory=FakeSession,
                     symbols=['2330.TW', '6488.TWO'])
    assert result['state'] == 'ok' and result['stored'] == 1 and result['incomplete'] == 1
    assert set(stored) == {'intraday:minute:2026-12-15:2330.TW', 'spark:intraday:failed:2026-12-15'}
    assert stored['spark:intraday:failed:2026-12-15'] == {'symbols': ['6488.TWO']}
    assert reserved == [('spark:intraday:login:2026-12-15', 2), ('spark:account:login:2026-12-15', 7)]
    assert result['last_bar_times'] == {'13:30': 1, '10:40': 1}
    assert result['incomplete_reasons'] == {'few_bars': 1}
    assert 'TW' not in str({k: v for k, v in result.items() if k != 'session'})


def _fake_spark(monkeypatch):
    from app.providers import yuanta_spark as ys

    @contextmanager
    def pfx(env, failures):
        yield '/tmp/none.pfx'
    monkeypatch.setattr(ys, 'pfx_from_env', pfx)
    monkeypatch.setattr(ys.SparkSettings, 'from_env', classmethod(lambda cls, env, pfx_path=None: object()))


def test_run_with_no_complete_session_fails(monkeypatch):
    _fake_spark(monkeypatch)
    result = job.run({}, ctx=ctx({}, []), session_factory=FakeSession, symbols=['6488.TWO'])
    assert result['state'] == 'failed' and result['error'] == 'no_complete_session'


def test_cap_applies_after_skipping_finished_and_incomplete_summary_is_refetched(monkeypatch):
    _fake_spark(monkeypatch)
    monkeypatch.setattr(job, 'MAX_SYMBOLS', 1)
    good = minute.summarize(bars(), '2026-12-15')
    stored = {'intraday:minute:2026-12-15:1101.TW': good,
              'intraday:minute:2026-12-15:2330.TW': {**good, 'last': '2026-12-15T13:29:00+08:00'}}
    made = []
    def factory(settings, log_dir=None):
        made.append(FakeSession(settings))
        return made[-1]
    result = job.run({}, ctx=ctx(stored, []), session_factory=factory, symbols=['1101.TW', '2330.TW'])
    assert result['missing'] == 1 and [c[0] for c in made[0].calls] == ['2330.TW']
    assert minute.complete(stored['intraday:minute:2026-12-15:2330.TW'], '2026-12-15')


def test_run_before_close_does_not_log_in():
    c = ctx({}, [])
    c['now'] = lambda: datetime(2026, 12, 15, 10, 0, tzinfo=TAIPEI)
    assert job.run({}, ctx=c, symbols=['2330.TW'])['state'] == 'closed'


def test_account_budget_refusal_stops_before_login():
    c = ctx({}, [])
    c['reserve'] = lambda key, cap: not key.startswith('spark:account:')
    assert job.run({}, ctx=c, session_factory=None, symbols=['2330.TW'])['error'] == 'account_login_cap'


def test_run_skips_login_when_up_to_date():
    stored = {'intraday:minute:2026-12-15:2330.TW': minute.summarize(bars(), '2026-12-15')}
    reserved = []
    result = job.run({}, ctx=ctx(stored, reserved), session_factory=None, symbols=['2330.TW'])
    assert result['state'] == 'up_to_date' and reserved == []


def test_rerun_is_refused():
    assert job.run({'GITHUB_RUN_ATTEMPT': '2'}, ctx=ctx({}, []), symbols=[])['error'] == 'rerun_not_allowed'


def test_report_ranks_intraday_only_with_verified_summary(monkeypatch):
    from app.day_trader import reporting
    from app import db
    s = minute.summarize(bars('2026-12-14'), '2026-12-14')
    official = {'source': '臺灣證券交易所 TWSE', 'price_basis': '未還原收盤價'}
    quotes = [{'symbol': '2330.TW', 'date': '2026-12-14', 'price': 101.0, 'rating': {'checks': []}, **official},
              {'symbol': '2317.TW', 'date': '2026-12-14', 'price': 99.0, 'rating': {'checks': []}, **official},
              {'symbol': '2412.TW', 'date': '2026-12-14', 'price': 101.0, 'rating': {'checks': []}}]
    monkeypatch.setattr('app.services.watchlist.watches', lambda u: ['2330.TW', '2317.TW', '2412.TW'])
    monkeypatch.setattr('app.services.research.quotes_for', lambda symbols: quotes)
    monkeypatch.setattr('app.services.multifactor.rated_many', lambda items, user: items)
    monkeypatch.setattr('app.services.freshness.market_usable', lambda q, *a: True)
    monkeypatch.setattr(db, 'get_many', lambda keys: {k: {**s} for k in keys})
    monkeypatch.setattr(reporting, 'put', lambda *a: None)
    report = reporting.refresh_cached('alice', '2026-12-14')
    assert [r['symbol'] for r in report['rankings']['intraday']] == ['2330.TW']
    # 2317: close differs; 2412: price has no official source.
    assert report['skipped']['unverified_minute_bars'] == 2
    assert 'intraday' not in report['mode_status']
    assert {s for s, codes in report['gaps'].items() if 'minute:unverified' in codes} == {'2317.TW', '2412.TW'}


def test_missing_opening_or_old_version_is_incomplete():
    assert minute.summarize(bars()[20:] + [], '2026-12-15') is None
    s = minute.summarize(bars(), '2026-12-15')
    assert not minute.complete({**s, 'version': 1}, '2026-12-15')
    assert not minute.complete({**s, 'first': '2026-12-15T09:20:00+08:00'}, '2026-12-15')


class FailingSession(FakeSession):
    def kline(self, symbol, period, start, end):
        if symbol == '1101.TW':
            raise RuntimeError('boom')
        return super().kline(symbol, period, start, end)


def test_failed_symbol_is_remembered_and_tried_last(monkeypatch):
    _fake_spark(monkeypatch)
    stored = {}
    result = job.run({}, ctx=ctx(stored, []), session_factory=FailingSession, symbols=['1101.TW', '2330.TW'])
    assert result['state'] == 'failed' and stored['spark:intraday:failed:2026-12-15'] == {'symbols': ['1101.TW']}
    result = job.run({}, ctx=ctx(stored, []), session_factory=FailingSession, symbols=['1101.TW', '2330.TW'])
    assert result['stored'] == 1 and 'intraday:minute:2026-12-15:2330.TW' in stored


def test_wanted_symbols_are_not_capped_before_skipping_finished(monkeypatch):
    monkeypatch.setattr('app.services.accounts.can_use_personal', lambda u: True)
    lists = {'a': [f'{1000 + i}.TW' for i in range(30)], 'b': [f'{2000 + i}.TW' for i in range(30)],
             'c': [f'{3000 + i}.TW' for i in range(30)]}
    out = job.wanted_symbols(lambda: list(lists), lists.__getitem__, lambda u: {'enabled': True})
    assert len(out) == 90


def test_exact_thresholds_pass_and_just_below_fail():
    base = {'open': 10.0, 'low': 10.0, 'high': 10.2, 'close': 10.2, 'vwap': 10.1, 'close_1300': 10.1}
    checks = {c['metric']: c['passed'] for c in minute.score(base)[1]}
    assert checks['range_pct'] is True
    position = {**base, 'high': 10.75, 'close': 10.45, 'vwap': 10.4, 'close_1300': 10.4}
    assert {c['metric']: c['passed'] for c in minute.score(position)[1]}['close_position'] is True
    below = {**position, 'close': 10.44}
    assert {c['metric']: c['passed'] for c in minute.score(below)[1]}['close_position'] is False
    narrow = {**base, 'high': 10.19, 'close': 10.19}
    assert {c['metric']: c['passed'] for c in minute.score(narrow)[1]}['range_pct'] is False


def test_vwap_kept_at_full_precision_for_the_close_vwap_check():
    session = bars()
    for b in session:
        b.update(open=9.0, high=9.0, low=9.0, close=9.0)
    session[0].update(high=9.01, close=9.01, open=9.01)   # Lifts the VWAP a hair above 9.00.
    s = minute.summarize(session, '2026-12-15')
    assert s['vwap'] > 9.0
    assert {c['metric']: c['passed'] for c in minute.score(s)[1]}['close_vwap'] is False


def test_vwap_float_noise_neither_passes_a_real_gap_nor_rejects_a_flat_session():
    s = {'open': 9.0, 'low': 9.0, 'high': 9.01, 'close': 9.0, 'vwap': 9.000000247822262, 'close_1300': 9.0}
    assert {c['metric']: c['passed'] for c in minute.score(s)[1]}['close_vwap'] is False
    flat = bars()
    for b in flat:
        b.update(open=9.01, high=9.01, low=9.01, close=9.01, volume_raw=7)
    summary = minute.summarize(flat, '2026-12-15')
    assert minute.complete(summary, '2026-12-15')


def test_check_says_not_needed_once_login_budget_is_spent(monkeypatch):
    monkeypatch.setattr(job, 'wanted_symbols', lambda: ['2330.TW'])
    c = ctx({}, [])
    c['used'] = lambda key: 2 if key.startswith('spark:intraday:') else 0
    assert job.check(c) == {'needed': False, 'symbols': 1, 'missing': 1, 'state': 'login_budget_spent'}
    c['used'] = lambda key: 7 if key.startswith('spark:account:') else 0
    assert job.check(c)['needed'] is False
    c['used'] = lambda key: 1
    assert job.check(c)['needed'] is True


def test_budget_used_reads_without_reserving():
    from app.db import budget_used, reserve_budget
    assert budget_used('spark:test:x') == 0
    assert reserve_budget('spark:test:x', 2)
    assert budget_used('spark:test:x') == 1 and budget_used('spark:test:x') == 1


def test_incomplete_reason_codes_name_the_failed_check():
    day = '2026-12-15'
    assert minute.summarize_why(bars(), day)[1] == ''
    assert minute.summarize_why(bars(count=200), day) == (None, 'few_bars')
    assert minute.summarize_why(bars()[:-1], day) == (None, 'no_close_bar')
    late = bars(count=275)[5:]   # Enough bars, but the first one is 09:06.
    assert minute.summarize_why(late, day) == (None, 'late_first_bar')
    gap = [b for b in bars() if not b['time'].startswith(day + 'T13:00')]
    assert minute.summarize_why(gap, day) == (None, 'no_1300_bar')
    dup = bars() + [bars()[3]]
    assert minute.summarize_why(dup, day) == (None, 'duplicate_time')
    bad = bars(); bad[5] = {**bad[5], 'volume_raw': -1}
    assert minute.summarize_why(bad, day) == (None, 'bad_value')
    assert minute.summarize_why([{'time': 'x'}], day) == (None, 'bad_row')


def test_order_symbols_puts_live_orders_first_and_skips_bad_rows():
    import json
    from types import SimpleNamespace as Row
    from jobs import spark_intraday as job
    orders = [Row(symbol='6488', intent_id='a'), Row(symbol='2330', intent_id='b'),
              Row(symbol='bad;', intent_id='c'), Row(symbol='2330', intent_id='b'), Row(symbol='1101', intent_id='x'),
              Row(symbol='2603', intent_id='n')]
    payloads = {'a': json.dumps({'market': 'TWO'}), 'b': json.dumps({}), 'c': '{}', 'n': 'null'}

    def read_intent(i):
        if i not in payloads:
            raise LookupError(i)
        return Row(payload=payloads[i])
    assert job.order_symbols('2026-12-01', lambda day: orders, read_intent) == ['6488.TWO', '2330.TW']
    assert job.order_symbols('2026-12-01', lambda day: 1 / 0, read_intent) == []


def test_short_session_after_1430_is_stored_labelled_and_not_fetched_again(monkeypatch):
    """few_bars after 14:30: kept under its own key, never a summary (當沖 eligibility unchanged)."""
    _fake_spark(monkeypatch)
    stored, reserved = {}, []
    late = {**ctx(stored, reserved), 'now': lambda: datetime(2026, 12, 15, 15, 0, tzinfo=TAIPEI)}
    result = job.run({}, ctx=late, session_factory=FakeSession, symbols=['2330.TW', '6488.TWO'])
    assert result['state'] == 'ok' and result['stored'] == 1 and result['thin_stored'] == 1
    thin = stored['intraday:minute:thin:2026-12-15:6488.TWO']
    assert thin['kind'] == 'thin_session' and thin['reason'] == 'few_bars' and thin['bars'] == 100
    assert 'intraday:minute:2026-12-15:6488.TWO' not in stored
    assert not minute.complete(thin, '2026-12-15') and minute.is_thin(thin, '2026-12-15')
    assert 'spark:intraday:failed:2026-12-15' not in stored
    assert job.missing(['2330.TW', '6488.TWO'], '2026-12-15', late['get_many']) == []


def test_short_session_before_1430_is_retried_not_stored(monkeypatch):
    _fake_spark(monkeypatch)
    stored = {}
    result = job.run({}, ctx=ctx(stored, []), session_factory=FakeSession, symbols=['6488.TWO'])
    assert result['state'] == 'failed' and 'thin_stored' not in result
    assert not any(':thin:' in k for k in stored)
    assert job.missing(['6488.TWO'], '2026-12-15', lambda keys: {k: stored[k] for k in keys if k in stored}) == ['6488.TWO']


def test_thin_record_needs_the_same_day_and_few_bars():
    thin = minute.summarize_thin(bars(count=100), '2026-12-15')
    assert minute.is_thin(thin, '2026-12-15') and not minute.is_thin(thin, '2026-12-16')
    assert minute.summarize_thin(bars(), '2026-12-15') is None          # Full session: not thin.
    assert minute.summarize_thin([], '2026-12-15') is None
    broken = bars(count=50)
    broken[3] = {**broken[3], 'close': -1}
    assert minute.summarize_thin(broken, '2026-12-15') is None


def test_short_session_with_rejected_rows_is_retried(monkeypatch):
    _fake_spark(monkeypatch)

    class Rejecting(FakeSession):
        def kline(self, symbol, period, start, end):
            return bars(start.isoformat(), 100), 3
    stored = {}
    late = {**ctx(stored, []), 'now': lambda: datetime(2026, 12, 15, 15, 0, tzinfo=TAIPEI)}
    job.run({}, ctx=late, session_factory=Rejecting, symbols=['6488.TWO'])
    assert not any(':thin:' in k for k in stored)
    assert stored['spark:intraday:failed:2026-12-15'] == {'symbols': ['6488.TWO']}
