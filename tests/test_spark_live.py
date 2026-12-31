import json
from datetime import datetime

import pytest

from app.db import get, init_db, put
from app.services import spark_live as sl
from jobs import spark_live as job

T = sl.TAIPEI


@pytest.fixture(autouse=True)
def clean():
    init_db()
    for key in (sl.WANT_KEY, sl.HEARTBEAT_KEY, sl.DISPATCH_KEY, sl.QUOTE_PREFIX + '2330.TW'):
        put(key, None)
    yield


def at(h, m, s=0):
    return datetime(2026, 12, 15, h, m, s, tzinfo=T)


def test_wants_expire_and_cap():
    now = at(10, 0).timestamp()
    record = {f'{1000 + i}.TW': now - i for i in range(60)}
    record['9999.TW'] = now - sl.WANT_SECONDS - 1
    wants = sl.active_wants(now, record)
    assert len(wants) == sl.MAX_SYMBOLS and wants[0] == '1000.TW' and '9999.TW' not in wants
    sl.want('2330', 'TW', now)
    sl.want('2317', 'TW', now + 10)  # Different symbol: written.
    assert set(get(sl.WANT_KEY)) == {'2330.TW', '2317.TW'}


def test_read_quote_freshness_and_session():
    now = at(10, 0)
    base = {'fetched_epoch': now.timestamp() - 3, 'quote_time': '2026-12-15T09:59:59+08:00', 'last': '100.50',
            'bid': '100.00', 'high': None, 'low': None}
    put(sl.QUOTE_PREFIX + '2330.TW', base)
    assert sl.read_quote('2330', 'TW', now)['price'] == '100.50'
    put(sl.QUOTE_PREFIX + '2330.TW', {**base, 'last': None})
    assert sl.read_quote('2330', 'TW', now)['basis'] == 'bid'
    put(sl.QUOTE_PREFIX + '2330.TW', {**base, 'fetched_epoch': now.timestamp() + 10})
    assert sl.read_quote('2330', 'TW', now)['price'] == '100.50'  # Runner clock 10 s ahead.
    put(sl.QUOTE_PREFIX + '2330.TW', {**base, 'fetched_epoch': now.timestamp() - 31})
    assert sl.read_quote('2330', 'TW', now) is None
    put(sl.QUOTE_PREFIX + '2330.TW', {**base, 'quote_time': '2026-12-14T13:30:00+08:00'})
    assert sl.read_quote('2330', 'TW', now) is None  # Yesterday.
    put(sl.QUOTE_PREFIX + '2330.TW', {**base, 'quote_time': '2026-12-15T08:59:00+08:00'})
    assert sl.read_quote('2330', 'TW', now) is None  # Pre-open.
    put(sl.QUOTE_PREFIX + '2330.TW', {**base, 'quote_time': '2026-12-15T09:54:00+08:00'})
    assert sl.read_quote('2330', 'TW', now) is None  # Re-read every few seconds but six minutes old.
    put(sl.QUOTE_PREFIX + '2330.TW', {**base, 'quote_time': '2026-12-15T10:02:00+08:00'})
    assert sl.read_quote('2330', 'TW', now) is None  # In the future.
    put(sl.QUOTE_PREFIX + '2330.TW', {**base, 'quote_time': 'garbage'})
    assert sl.read_quote('2330', 'TW', now) is None


def test_ensure_watcher_states(monkeypatch):
    sent = []
    monkeypatch.setattr(sl, '_spawn', lambda target, *args: sent.append(args))
    env = {'GITHUB_DISPATCH_TOKEN': 'tok'}
    assert sl.ensure_watcher(at(10, 0), True, {}) == 'off'
    assert sl.ensure_watcher(at(8, 30), True, env) == 'closed'
    assert sl.ensure_watcher(at(13, 25), True, env) == 'closed'
    assert sl.ensure_watcher(at(10, 0), False, env) == 'closed'
    assert sl.ensure_watcher(at(10, 0), True, env) == 'starting' and len(sent) == 1
    assert sent[0] == ('tok', 'lungDa/Stock-research-robot')
    assert sl.ensure_watcher(at(10, 3), True, env) == 'starting' and len(sent) == 1
    assert sl.ensure_watcher(at(10, 7), True, env) == 'failed' and len(sent) == 1
    put(sl.HEARTBEAT_KEY, {'state': 'running', 'at': at(10, 8).timestamp()})
    assert sl.ensure_watcher(at(10, 8, 30), True, env) == 'live'
    put(sl.HEARTBEAT_KEY, {'state': 'stopped', 'at': at(10, 8).timestamp()})
    assert sl.ensure_watcher(at(10, 8, 30), True, env) == 'failed'


def test_starting_survives_the_last_start_cutoff(monkeypatch):
    monkeypatch.setattr(sl, '_spawn', lambda target, *args: None)
    env = {'GITHUB_DISPATCH_TOKEN': 'tok'}
    assert sl.ensure_watcher(at(13, 19, 50), True, env) == 'starting'
    assert sl.ensure_watcher(at(13, 21), True, env) == 'starting'
    assert sl.ensure_watcher(at(13, 27), True, env) == 'closed'  # Past START_WAIT and the cut-off.
    assert sl.ensure_watcher(at(13, 36), True, env) == 'closed'


def test_daily_dispatch_cap(monkeypatch):
    sent = []
    monkeypatch.setattr(sl, '_spawn', lambda target, *args: sent.append(args))
    monkeypatch.setattr(sl, 'acquire_lease', lambda key, seconds: 'owner')
    env = {'GITHUB_DISPATCH_TOKEN': 'tok'}
    states = [sl.ensure_watcher(at(9, 0 + 11 * i), True, env) for i in range(6)]
    assert states[:4] == ['starting'] * 4 and states[4:] == ['limit', 'limit'] and len(sent) == 4


def test_dispatch_never_logs_token(monkeypatch, caplog):
    import requests

    def post(url, **kw):
        assert url.endswith('/actions/workflows/spark-live.yml/dispatches') and kw['json'] == {'ref': 'main'}
        raise requests.ConnectionError('secret-token in message')
    monkeypatch.setattr(requests, 'post', post)
    with caplog.at_level('INFO', logger='uvicorn.error'):
        sl._dispatch('secret-token', 'o/r')
    assert 'secret-token' not in caplog.text and 'ConnectionError' in caplog.text


class FakeSession:
    def __init__(self, settings, log_dir=None):
        self.calls = []
        self.cleanup_failures = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def watchlist(self, symbols):
        self.calls.append(list(symbols))
        return {s: {'quote_time': '2026-12-15T10:00:00+08:00', 'last': 100.5, 'bid': 100.0, 'high': None,
                    'low': 99.0, 'ask': None, 'open': None, 'previous_close': 99.5} for s in symbols}, 0


def run_job(start, *, steps=3, wants=None, heartbeat=None, trading_day=True, write=None, reserve=None,
            needs_orders=lambda day: False, env_extra=None, session_cls=None, **extra):
    clock = {'t': start.timestamp()}
    store = {sl.WANT_KEY: wants if wants is not None else {'2330.TW': start.timestamp()},
             sl.HEARTBEAT_KEY: heartbeat or {}}
    writes = []
    sessions = []

    def factory(settings, log_dir=None, allow_orders=False):
        sessions.append((session_cls or FakeSession)(settings, log_dir))
        sessions[-1].allow_orders = allow_orders
        return sessions[-1]

    def sleep(seconds):
        clock['t'] += seconds
        if len(writes) >= steps:
            clock['t'] = start.replace(hour=13, minute=35).timestamp()

    def default_write(docs):
        writes.append(docs)
    import tempfile
    pfx = tempfile.NamedTemporaryFile(suffix='.pfx', delete=False)
    pfx.write(b'x')
    pfx.close()
    env = {'YUANTA_SPARK_ACCOUNT': 'S981R1234567', 'YUANTA_SPARK_PASSWORD': 'p', 'YUANTA_SPARK_PFX_PATH': pfx.name,
           'YUANTA_SPARK_PFX_PASSWORD': 'q', 'YUANTA_SPARK_SDK_DIR': '/tmp', 'YUANTA_SPARK_ENV': 'PROD',
           **(env_extra or {})}
    result = job.run(env, session_factory=factory, clock=lambda: clock['t'], sleep=sleep,
                     read=lambda key, default=None: store.get(key, default), write=write or default_write,
                     trading_day=trading_day, reserve=reserve or (lambda key, cap: True),
                     needs_orders=needs_orders, **extra)
    import os
    os.unlink(pfx.name)
    return result, writes, sessions


def test_job_polls_until_close_and_stops_heartbeat():
    result, writes, sessions = run_job(at(10, 0))
    assert result['state'] == 'ok' and result['polls'] == 2 and result['max_symbols'] == 1
    quote = writes[1][sl.QUOTE_PREFIX + '2330.TW']
    assert quote['last'] == '100.50' and quote['high'] is None and quote['low'] == '99.00'
    assert writes[1][sl.HEARTBEAT_KEY]['state'] == 'running'
    assert writes[-1][sl.HEARTBEAT_KEY]['state'] == 'stopped'
    assert sessions[0].calls == [['2330.TW']] * 2
    assert '2330' not in str(result)  # Public log: counts only.


def test_job_refuses_closed_duplicate_and_rerun():
    assert run_job(at(13, 40))[0]['state'] == 'closed'
    assert run_job(at(10, 0), trading_day=False)[0]['state'] == 'closed'
    alive = {'state': 'running', 'at': at(10, 0).timestamp() - 5}
    result, writes, sessions = run_job(at(10, 0), heartbeat=alive)
    assert result['state'] == 'duplicate' and not sessions and not writes
    assert job.run({'GITHUB_RUN_ATTEMPT': '2'})['state'] == 'refused'


def test_job_start_guards():
    result, writes, sessions = run_job(at(10, 0), wants={})
    assert result['state'] == 'idle' and not sessions and not writes
    assert run_job(at(8, 30))[0]['state'] == 'closed'
    assert run_job(at(13, 26))[0]['state'] == 'closed'
    result, writes, sessions = run_job(at(10, 0), reserve=lambda key, cap: False)
    assert result['error'] == 'daily_login_cap' and not sessions
    seen = []
    run_job(at(10, 0), reserve=lambda key, cap: seen.append((key, cap)) or True)
    assert seen == [('spark:live:login:2026-12-15', sl.LOGINS_PER_DAY),
                    ('spark:account:login:2026-12-15', sl.ACCOUNT_LOGINS_PER_DAY)]
    result, _, sessions = run_job(at(10, 0), reserve=lambda key, cap: key.startswith('spark:live:'))
    assert result['error'] == 'account_login_cap' and not sessions


def test_job_stops_after_repeated_write_failures():
    failing = {'n': 0}

    def flaky(docs):
        failing['n'] += 1
        if failing['n'] >= 2:
            raise RuntimeError('db down')
    result, _, _ = run_job(at(10, 0), steps=10 ** 6, write=flaky)
    assert result['state'] == 'failed' and result['error'] == 'store_unavailable'
    assert result['write_failures'] == job.MAX_WRITE_FAILURES


class FakeExecutor:
    def __init__(self, broker):
        self.steps = []
        from app.trading.live_executor import Counters
        self.counters = Counters()

    def step(self, local, mono):
        self.steps.append(local)
        self.counters.basket_shapes.update({'other5', 'equal'})

    def settling_done(self, day):
        return True


def test_job_runs_executor_when_orders_are_due_even_without_quote_wants():
    made, allow = [], []

    def factory(broker):
        made.append(FakeExecutor(broker))
        return made[-1]
    result, writes, sessions = run_job(at(9, 0), wants={}, needs_orders=lambda day: True, executor_factory=factory)
    assert result['state'] == 'ok' and result['orders_due'] is True and result['orders_allowed'] is False
    assert len(made) == 1 and len(made[0].steps) == result['polls']
    assert result['orders']['sent'] == 0 and '2330' not in str(result)
    assert result['orders']['basket_shapes'] == ['equal', 'other5']  # Labels only, JSON-safe.
    assert result['entry_risk_shadow'] == {'status': 'unavailable', 'reason': 'no_lease'}
    assert result['safety']['prod_orders'] is False and result['safety']['kill_switch_at_start'] is False
    assert result['safety']['buy_ready'] is False and result['safety']['buy_limits_problem'] == 'limits_not_set'
    assert result['safety']['sell_limit_mode'] == 'position_only' and len(result['safety']['limits_set']) == 8
    json.dumps(result)


def test_safety_summary_has_switches_and_fixed_words_only():
    secret = 'k' * 40
    env = {'YUANTA_SPARK_ALLOW_PROD_ORDERS': 'true', 'TRADE_SIGNING_KEY': secret, 'TRADE_OWNER_LINE_ID': 'U' + 'c' * 32,
           'SPARK_MAX_SHARES_PER_ORDER': '1000', 'SPARK_MAX_NOTIONAL_PER_ORDER': '10000',
           'SPARK_MAX_ORDERS_PER_DAY': '10', 'SPARK_MAX_NOTIONAL_PER_DAY': '20000',
           'SPARK_MAX_SELL_SHARES_PER_ORDER': '999'}
    out = job.safety(env, lambda key, default=None: True)
    assert out['environment_prod'] is True and out['prod_orders'] is True and out['signing_key'] is True
    assert out['buy_ready'] is True and out['buy_limits_problem'] == ''
    assert (out['sell_limit_mode'], out['sell_ready'], out['sell_limits_problem']) == (
        'blocked', False, 'sell_limits_incomplete')
    assert out['limits_set']['SPARK_MAX_SELL_SHARES_PER_ORDER'] is True
    assert out['limits_set']['SPARK_MAX_SELL_NOTIONAL_PER_DAY'] is False
    text = json.dumps(out)
    for value in (secret, 'ccc', '10000', '20000', '999'):
        assert value not in text

    def broken(key, default=None):
        raise RuntimeError('db down')
    bad = job.safety({'SPARK_MAX_SHARES_PER_ORDER': 'x', 'YUANTA_SPARK_ENV': 'uat'}, broken)
    assert bad['buy_ready'] is False and bad['buy_limits_problem'] == 'limits_not_set'
    assert bad['environment_prod'] is False and bad['kill_switch_at_start'] is True
    assert bad['kill_switch_readable'] is False
    full = dict(env, SPARK_MAX_SELL_NOTIONAL_PER_ORDER='5000', SPARK_MAX_SELL_ORDERS_PER_DAY='4',
                SPARK_MAX_SELL_NOTIONAL_PER_DAY='abc')
    assert job.safety(full, lambda k, d=None: False)['sell_limits_problem'] == 'invalid_limit'


def test_uat_run_never_reads_the_ledger_or_builds_an_executor():
    asked, made = [], []
    result, _, sessions = run_job(at(9, 0), env_extra={'YUANTA_SPARK_ENV': 'UAT',
                                                                          'YUANTA_SPARK_ALLOW_PROD_ORDERS': 'true'},
                                  needs_orders=lambda day: asked.append(day) or True,
                                  executor_factory=lambda broker: made.append(broker))
    assert asked == [] and made == [] and result['orders_due'] is False and result['orders_env'] == 'not_prod'
    assert result.get('orders_allowed') is False and sessions[0].allow_orders is False

def test_job_starts_executor_for_an_order_confirmed_mid_run():
    made, due = [], {'v': False}
    mono = {'t': 0.0}

    def factory(broker):
        made.append(FakeExecutor(broker))
        return made[-1]

    def monotonic():
        mono['t'] += 30
        return mono['t']

    def needs(day):
        return due['v']
    result, writes, _ = run_job(at(10, 0), steps=6, needs_orders=needs, executor_factory=factory,
                                monotonic=monotonic)
    assert not made  # Nothing due at all.
    due['v'] = True
    mono['t'] = 0.0
    calls = {'n': 0}

    def later(day):
        calls['n'] += 1
        return calls['n'] > 1  # Not due at start, due at the first re-check.
    result, writes, _ = run_job(at(10, 0), steps=6, needs_orders=later, executor_factory=factory,
                                monotonic=monotonic)
    assert len(made) == 1 and made[0].steps and result['orders_due'] is True


def test_job_stops_after_repeated_executor_errors():
    class Broken(FakeExecutor):
        def step(self, local, mono):
            raise ValueError('boom')
    result, _, _ = run_job(at(10, 0), steps=10 ** 6, needs_orders=lambda day: True,
                           executor_factory=lambda broker: Broken(broker))
    assert result['state'] == 'failed' and result['error'] == 'executor_failed'
    assert result['executor_errors'] == 5


def test_executor_keeps_the_session_after_the_close_until_settled():
    made = []

    class Slow(FakeExecutor):
        def settling_done(self, day):
            return len(self.steps) >= 4

    def factory(broker):
        made.append(Slow(broker))
        return made[-1]
    result, writes, sessions = run_job(at(9, 0), steps=1, wants={}, needs_orders=lambda day: True,
                                       executor_factory=factory)
    assert result['state'] == 'ok' and len(made[0].steps) == 4
    after = [w for w in writes[1:] if any(k.startswith(sl.QUOTE_PREFIX) for k in w)]
    assert after == []  # No quote polling after the close.


def test_entry_risk_shadow_failure_keeps_the_run_result(monkeypatch):
    from app.trading import live_entry_risk

    def boom(owner):
        raise RuntimeError('db')
    monkeypatch.setattr(live_entry_risk, 'shadow', boom)

    class Leased(FakeExecutor):
        owner = 'Uowner'
        _owner_token = 'tok'

        def hold_lease(self):
            raise AssertionError('the shadow must not renew or take the lease')
    result, _, _ = run_job(at(9, 0), wants={}, needs_orders=lambda day: True, executor_factory=Leased)
    assert result['state'] == 'ok'
    assert result['entry_risk_shadow'] == {'status': 'unavailable', 'reason': 'error'}


def test_entry_risk_shadow_skips_without_a_lease(monkeypatch):
    from app.trading import live_entry_risk
    called = []
    monkeypatch.setattr(live_entry_risk, 'shadow', lambda owner: called.append(owner))

    class NoLease(FakeExecutor):
        owner = 'Uowner'
        _owner_token = None
    result, _, _ = run_job(at(9, 0), wants={}, needs_orders=lambda day: True, executor_factory=NoLease)
    assert result['state'] == 'ok' and called == []
    assert result['entry_risk_shadow'] == {'status': 'unavailable', 'reason': 'no_lease'}


def test_job_starts_late_only_to_settle():
    made = []

    def factory(broker):
        made.append(FakeExecutor(broker))
        return made[-1]
    late = dict(wants={}, needs_orders=lambda day: True, executor_factory=factory)
    assert run_job(at(13, 26), needs_settle=lambda day: False, **late)[0]['state'] == 'closed'
    assert run_job(at(14, 3), needs_settle=lambda day: True, **late)[0]['state'] == 'closed'
    uat = {'YUANTA_SPARK_ENV': 'UAT'}
    assert run_job(at(13, 26), needs_settle=lambda day: True, env_extra=uat, **late)[0]['state'] == 'closed'
    assert not made
    result, _, sessions = run_job(at(13, 26), needs_settle=lambda day: True, **late)
    assert result['state'] == 'ok' and len(made) == 1 and sessions[0].calls == []


def test_failed_query_is_named_without_its_message():
    from app.providers import yuanta_spark as ys

    class Broken(FakeExecutor):
        def step(self, local, mono):
            raise ys.SparkError('query_failed', 'order_trade_report TimeoutException')
    result, _, _ = run_job(at(9, 0), wants={}, needs_orders=lambda day: True, executor_factory=Broken)
    assert (result['error'], result['query'], result['query_error']) == (
        'query_failed', 'order_trade_report', 'TimeoutException')

    class Odd(FakeExecutor):
        def step(self, local, mono):
            raise ys.SparkError('query_failed', 'S981R1234567 secret')
    result, _, _ = run_job(at(9, 0), wants={}, needs_orders=lambda day: True, executor_factory=Odd)
    assert 'query' not in result and 'S981R' not in str(result)


class FakeAlerts:
    def __init__(self, symbols):
        self._symbols, self.seen = symbols, []
        self.counts = {'alert_symbols': len(symbols), 'alerts_sent': 0}

    def symbols(self, local):
        return list(self._symbols)

    def poll(self, fetch, now_fn):
        self.seen.append(sorted(fetch(self._symbols)))


def test_price_alerts_alone_start_the_watcher_and_are_polled_without_storing_quotes():
    alerts = FakeAlerts(['2317.TW'])
    result, writes, sessions = run_job(at(10, 0), wants={}, alerts=alerts)
    assert result['state'] == 'ok' and result['alert_symbols'] == 1
    assert sessions[0].calls[0] == ['2317.TW'] and alerts.seen[0] == ['2317.TW']
    assert all(sl.QUOTE_PREFIX + '2317.TW' not in docs for docs in writes)
    assert '2317' not in json.dumps(result)


def test_price_alerts_use_their_own_query_and_never_stop_the_loop():
    alerts = FakeAlerts(['2317.TW'])
    result, writes, sessions = run_job(at(10, 0), alerts=alerts)
    assert sessions[0].calls[:2] == [['2330.TW'], ['2317.TW']]
    assert sl.QUOTE_PREFIX + '2330.TW' in writes[1] and sl.QUOTE_PREFIX + '2317.TW' not in writes[1]
    from app.services.price_alert_watch import AlertWatch
    broken = AlertWatch('U' + '0' * 32, rules=lambda o: {'2317.TW': {'upper': '1', 'updated_at': 'x'}},
                        eligible=lambda o: True, send=None, read=None, write=None, monotonic=lambda: 0.0)

    class Failing(FakeSession):
        def watchlist(self, symbols):
            if symbols == ['2317.TW']:
                raise RuntimeError('alert query')
            return super().watchlist(symbols)
    result, writes, _ = run_job(at(10, 0), alerts=broken, session_cls=Failing)
    assert result['state'] == 'ok' and result['alert_poll_errors'] >= 1


def test_no_alerts_after_the_session_and_idle_without_any_work():
    result, _, sessions = run_job(at(13, 31), wants={}, alerts=FakeAlerts(['2317.TW']))
    assert result['state'] == 'closed' and not sessions          # past the last start
    result, _, sessions = run_job(at(10, 0), wants={}, alerts=FakeAlerts([]))
    assert result['state'] == 'idle' and not sessions


def test_alert_watch_needs_a_line_owner():
    assert job.alert_watch({}, None, None, None) is None
    assert job.alert_watch({'TRADE_OWNER_LINE_ID': 'U' + 'a' * 32}, None, None, None) is not None
