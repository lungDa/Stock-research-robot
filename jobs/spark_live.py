"""Intraday quote watcher for the LINE order card (Yuanta SPARK, read-only).

Started on demand by Render or by ``trade-wake.yml`` (workflow
``spark-live.yml``). Logs in once, then every few seconds reads the SPARK
watchlist snapshot for the symbols the card asked for in the last 20 minutes
and stores one quote per symbol, until 13:35 Taipei. When armed LINE-card
orders need work today, the same session runs ``app.trading.live_executor``
(orders only when YUANTA_SPARK_ALLOW_PROD_ORDERS=true) and, after the close,
keeps the session (no quotes) until the day is settled, at most 14:25. Prints one JSON line
with counts only: no symbols, prices or account data, because this
repository's Actions logs are public; order details go to the owner's LINE.

Usage: python -m jobs.spark_live
"""
import json
import os
import re
import shutil
import tempfile
import time
from datetime import datetime

from app.providers import yuanta_spark as ys
from app.services import spark_live as sl

POLL_SECONDS = 3.0
ORDER_CHECK_SECONDS = 60.0
MAX_RUN_SECONDS = 5 * 3600 + 50 * 60   # Inside the workflow's 355-minute timeout (08:40 start -> 14:30).
MAX_WRITE_FAILURES = 20
STOP = (13, 35)
SAFE_ERRORS = ('KeyError', 'ValueError', 'TypeError', 'OSError', 'TimeoutError', 'RuntimeError',
               'ConnectionError', 'PermissionError', 'OperationalError')
SETTLE_STOP = (14, 25)   # With orders: keep the session for the after-close reports until settled.
SETTLE_LATEST_START = (14, 2)   # After LATEST_START only to settle: fills must hold 10 min before 14:15.
EARLIEST = (8, 40)
LATEST_START = (13, 25)  # A run queued behind another one may start a little after Render's 13:20 cut-off.


def _local(clock):
    return datetime.fromtimestamp(clock(), sl.TAIPEI)


def line_send(owner, text, event_id):  # pragma: no cover - calls LINE
    import uuid
    from app.channels import line
    line.push(owner, text, str(uuid.uuid5(uuid.NAMESPACE_URL, 'trade:' + event_id)))


def _environment(env):
    """The Yuanta environment this run logs in to, by the same rule as SparkSettings."""
    return env.get('YUANTA_SPARK_ENV', 'PROD').strip().upper() or 'PROD'


def safety(env, read):
    """Order switches and limits this run works with, as booleans and fixed words only (the log
    is public): no amounts, no account data."""
    from app.providers import yuanta_spark_orders as so

    def check(parse):
        try:
            parse()
            return True, ''
        except so.OrderRejected as exc:
            return False, exc.code
    buy_ok, buy_code = check(lambda: so.OrderLimits.required_from_env(env))
    try:
        sell_mode, _ = so.sell_limits_from_env(env)
        sell_ok, sell_code = True, ''
    except so.OrderRejected as exc:
        sell_mode, sell_ok, sell_code = 'blocked', False, exc.code
    try:
        kill, readable = bool(read('trade:kill', False)), True
    except Exception:
        kill, readable = True, False  # The executor treats an unreadable switch as on.
    return {'environment_prod': _environment(env) == 'PROD',
            'prod_orders': env.get('YUANTA_SPARK_ALLOW_PROD_ORDERS', '').strip() == 'true',
            'signing_key': len(env.get('TRADE_SIGNING_KEY', '')) >= 32,
            'owner_set': bool(env.get('TRADE_OWNER_LINE_ID', '').strip()),
            'kill_switch_at_start': kill, 'kill_switch_readable': readable,
            'buy_ready': buy_ok, 'buy_limits_problem': buy_code,
            'sell_limit_mode': sell_mode, 'sell_ready': sell_ok, 'sell_limits_problem': sell_code,
            'limits_set': {name: bool(env.get(name, '').strip())
                           for name in so.BUY_LIMIT_VARS + so.SELL_LIMIT_VARS}}


ALERT_STOP = (13, 30)   # Price alerts follow the regular session only.


def alert_watch(env, read, write, monotonic, send=None):
    """The owner's price-alert watcher for this run, or None (no owner configured)."""
    owner = env.get('TRADE_OWNER_LINE_ID', '').strip()
    if not re.fullmatch(r'U[0-9a-fA-F]{32}', owner):
        return None
    from app.services.accounts import can_use_personal
    from app.services.price_alert_watch import AlertWatch
    from app.services.price_alerts import list_rules
    return AlertWatch(owner, rules=list_rules, eligible=can_use_personal, send=send or line_send,
                      read=read, write=write, monotonic=monotonic)


def run(env=None, *, session_factory=ys.SparkSession, clock=time.time, sleep=time.sleep,
        read=None, write=None, trading_day=None, reserve=None, executor_factory=None, needs_orders=None, needs_settle=None,
        monotonic=time.monotonic, alerts=None):
    from app import db
    from app.services.trading_calendar import session as is_session
    env = os.environ if env is None else env
    read = read or db.get
    write = write or (lambda docs: db.put_many(docs, timeout_seconds=5))
    reserve = reserve or db.reserve_budget
    result = {'state': 'failed', 'polls': 0, 'max_symbols': 0, 'write_failures': 0}
    if env.get('GITHUB_RUN_ATTEMPT', '1') != '1':
        return {**result, 'state': 'refused', 'error': 'rerun_not_allowed'}
    now = _local(clock)
    day_open = is_session(now.date(), read) if trading_day is None else trading_day
    minute = (now.hour, now.minute)
    if not day_open or not EARLIEST <= minute <= SETTLE_LATEST_START:
        return {**result, 'state': 'closed'}
    if minute > LATEST_START:  # Only to finish the day's settlement after an earlier run failed.
        if needs_settle is None:
            from app.trading.live_executor import needs_settle
        if _environment(env) != 'PROD' or not needs_settle(now.date()):
            return {**result, 'state': 'closed'}
    if sl.watcher_alive(clock(), read(sl.HEARTBEAT_KEY, {})):
        return {**result, 'state': 'duplicate'}  # Another watcher is running.
    if needs_orders is None:
        from app.trading.live_executor import needs_run
        needs_orders = needs_run
    # Live LINE-card orders belong to Yuanta's production environment only. A test (UAT) run
    # watches quotes and never reads the order ledger, builds an executor or enables orders.
    production = _environment(env) == 'PROD'
    orders_due = production and bool(needs_orders(now.date()))
    result['orders_due'] = orders_due
    if not production:
        result['orders_env'] = 'not_prod'
    if alerts is None and production:
        alerts = alert_watch(env, read, write, monotonic)
    alert_symbols = alerts.symbols(now) if alerts is not None and minute < ALERT_STOP else []
    if not orders_due and not alert_symbols and not sl.active_wants(clock(), read(sl.WANT_KEY, {})):
        return {**result, 'state': 'idle'}  # Nobody asked recently (e.g. a stale queued run).
    # Every start is one SPARK login, and the account has a daily login cap: count before logging in.
    if not reserve(f'spark:live:login:{now.date().isoformat()}', sl.LOGINS_PER_DAY):
        return {**result, 'state': 'refused', 'error': 'daily_login_cap'}
    if not reserve(sl.account_login_key(now.date().isoformat()), sl.ACCOUNT_LOGINS_PER_DAY):
        return {**result, 'state': 'refused', 'error': 'account_login_cap'}
    started = clock()
    log_dir = tempfile.mkdtemp(prefix='spark-log-')
    failures = []
    certificate = {}
    session = None
    try:
        with ys.pfx_from_env(env, failures) as pfx:
            settings = ys.SparkSettings.from_env(env, pfx_path=pfx)
            production = production and str(getattr(settings, 'environment', '')).upper() == 'PROD'
            allow = production and env.get('YUANTA_SPARK_ALLOW_PROD_ORDERS', '').strip() == 'true'
            session = session_factory(settings, log_dir=log_dir, allow_orders=allow)
            result['orders_allowed'] = allow
            result['safety'] = safety(env, read)
            if production:  # PROD's certificate only; stored with the heartbeats, also when the login fails.
                result['certificate'], certificate = ys.cert_expiry_docs(pfx, env)
            with session:
                result['state'] = 'running'
                if executor_factory is None:
                    from app.services.trading_calendar import session as calendar_session
                    from app.trading.live_executor import Executor
                    executor_factory = lambda broker: Executor(  # noqa: E731
                        broker, env=env, is_session=lambda day: calendar_session(day, read),
                        notify_send=line_send)
                executor = executor_factory(session) if orders_due and production else None
                executor_errors = 0
                next_order_check = monotonic() + ORDER_CHECK_SECONDS
                write({sl.HEARTBEAT_KEY: {'state': 'running', 'at': clock(), 'symbols': 0, 'orders': allow},
                       **certificate})
                misses = 0
                while True:
                    tick = clock()
                    local = _local(clock)
                    if tick - started >= MAX_RUN_SECONDS or (local.hour, local.minute) >= SETTLE_STOP:
                        break
                    after_close = (local.hour, local.minute) >= STOP
                    if after_close and (executor is None or executor.settling_done(local.date())):
                        break
                    if production and executor is None and monotonic() >= next_order_check:
                        # An order confirmed while this watcher was already running (quotes only).
                        next_order_check = monotonic() + ORDER_CHECK_SECONDS
                        if needs_orders(local.date()):
                            executor = executor_factory(session)
                            orders_due = result['orders_due'] = True
                    if executor is not None:
                        try:
                            executor.step(local, monotonic())
                            executor_errors = 0
                        except ys.SparkError:
                            raise
                        except Exception:  # The ledger keeps every step safe to repeat.
                            executor_errors += 1
                            result['executor_errors'] = result.get('executor_errors', 0) + 1
                            if executor_errors >= 5:
                                raise ys.SparkError('executor_failed')
                    wants = [] if after_close else sl.active_wants(tick, read(sl.WANT_KEY, {}))
                    docs = {}
                    if wants:
                        quotes, _ = session.watchlist(wants)
                        fetched = clock()
                        docs = {sl.QUOTE_PREFIX + sym: sl.compact(snap, fetched) for sym, snap in quotes.items()}
                    if alerts is not None and (local.hour, local.minute) < ALERT_STOP:
                        # Its own guarded query: an alert failure never stops this loop.
                        alerts.poll(lambda symbols: session.watchlist(symbols)[0], lambda: _local(clock))
                    docs[sl.HEARTBEAT_KEY] = {'state': 'running', 'at': clock(), 'symbols': len(wants),
                                               'orders': allow}
                    try:
                        write(docs)
                        misses = 0
                    except Exception:
                        misses += 1
                        result['write_failures'] += 1
                        if misses >= MAX_WRITE_FAILURES:
                            raise ys.SparkError('store_unavailable')
                    result['polls'] += 1
                    result['max_symbols'] = max(result['max_symbols'], len(wants))
                    sleep(max(0.5, POLL_SECONDS - (clock() - tick)))
        result['state'] = 'ok'
    except ys.SparkError as exc:
        result['state'] = 'failed'
        result['error'] = exc.code if re.fullmatch(r'[a-z_]{1,40}', str(exc.code)) else 'spark_error'
        # Which query failed (a fixed name) and the exception type, nothing else of the message.
        name, _, kind = str(getattr(exc, 'detail', '')).partition(' ')
        if name in ys.QUERIES:
            result['query'] = name
            if re.fullmatch(r'[A-Za-z]{1,60}', kind):
                result['query_error'] = kind
    except Exception as exc:  # Only the type: SDK exception text may hold account data.
        result['state'] = 'failed'
        result['error'] = type(exc).__name__ if type(exc).__name__ in SAFE_ERRORS else 'exception'
    finally:
        if alerts is not None:
            result.update(alerts.counts)   # Counts only (public log).
        try:
            write({sl.HEARTBEAT_KEY: {'state': 'stopped', 'at': clock()}, **certificate})
        except Exception:
            failures.append('heartbeat')
        failures += list(getattr(session, 'cleanup_failures', []) or [])
        shutil.rmtree(log_dir, ignore_errors=True)
        executor = locals().get('executor')
        if executor is not None:
            # Shadow only, while this run still holds the executor lease (no other executor writes):
            # what the owner's entry-risk rules would say. Codes, no amounts; bounded wait.
            try:
                from app.trading.live_entry_risk import shadow
                # Only when this run got the lease at some point (best effort: the token alone does not
                # prove the lease is still valid). No renew here: a renew takes the lease row lock,
                # which the release below would then wait on. The read is read-only, takes only the
                # manifest's shared lock (as each executor pass does) and is bounded in time.
                held = bool(getattr(executor, '_owner_token', None))
                result['entry_risk_shadow'] = (shadow(getattr(executor, 'owner', ''))
                                               if held else {'status': 'unavailable', 'reason': 'no_lease'})
            except Exception:
                result['entry_risk_shadow'] = {'status': 'unavailable', 'reason': 'error'}
        if executor is not None:
            # Enforced entry-risk gate (codes only): not_evaluated when no buy came up this run.
            result['entry_risk'] = dict(getattr(executor, 'entry_risk', None) or {'status': 'not_evaluated'})
        if executor is not None and hasattr(executor, 'release'):
            try:
                executor.release()
            except Exception:
                failures.append('executor_lease')
        if executor is not None:
            counts = executor.counters
            result['orders'] = {'sent': counts.sent, 'accepted': counts.accepted, 'rejected': counts.rejected,
                                'unknown': counts.unknown, 'frozen': counts.frozen,
                                'closed_days': counts.closed_days, 'notices_sent': counts.notices_sent,
                                'rebuy_checks': sorted(getattr(counts, 'rebuy_checks', ()) or ()),
                                'basket_shapes': sorted(getattr(counts, 'basket_shapes', ()) or ())}
            # Shadow only: what the owner's entry-risk rules would say. Codes, no amounts.

        if failures:
            result['cleanup_failed'] = sorted(set(failures))
    return result


def main():
    from jobs.spark_probe import silence_process
    result_fd = silence_process()
    try:
        result = run()
    except Exception as exc:  # Never print SDK exception text.
        result = {'state': 'failed', 'error': type(exc).__name__}
    os.write(result_fd, (json.dumps(result, sort_keys=True) + '\n').encode())
    os.close(result_fd)
    os._exit(0 if result.get('state') in ('ok', 'closed', 'duplicate', 'idle') else 1)


if __name__ == '__main__':
    main()
