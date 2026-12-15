"""Intraday quote watcher for the LINE order card (Yuanta SPARK, read-only).

Started on demand by Render (workflow ``spark-live.yml``). Logs in once, then
every few seconds reads the SPARK watchlist snapshot for the symbols the card
asked for in the last 20 minutes and stores one quote per symbol, until 13:35
Taipei. Places no orders. Prints one JSON line with counts only: no symbols,
prices or account data, because this repository's Actions logs are public.

Usage: python -m jobs.spark_live
"""
import json
import os
import shutil
import tempfile
import time
from datetime import datetime

from app.providers import yuanta_spark as ys
from app.services import spark_live as sl

POLL_SECONDS = 3.0
MAX_RUN_SECONDS = 5 * 3600 + 20 * 60   # Inside the workflow's 330-minute timeout.
MAX_WRITE_FAILURES = 20
STOP = (13, 35)
EARLIEST = (8, 40)
LATEST_START = (13, 25)  # A run queued behind another one may start a little after Render's 13:20 cut-off.


def _local(clock):
    return datetime.fromtimestamp(clock(), sl.TAIPEI)


def run(env=None, *, session_factory=ys.SparkSession, clock=time.time, sleep=time.sleep,
        read=None, write=None, trading_day=None, reserve=None):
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
    if not day_open or not EARLIEST <= (now.hour, now.minute) <= LATEST_START:
        return {**result, 'state': 'closed'}
    if sl.watcher_alive(clock(), read(sl.HEARTBEAT_KEY, {})):
        return {**result, 'state': 'duplicate'}  # Another watcher is running.
    if not sl.active_wants(clock(), read(sl.WANT_KEY, {})):
        return {**result, 'state': 'idle'}  # Nobody asked recently (e.g. a stale queued run).
    # Every start is one SPARK login, and the account has a daily login cap: count before logging in.
    if not reserve(f'spark:live:login:{now.date().isoformat()}', sl.LOGINS_PER_DAY):
        return {**result, 'state': 'refused', 'error': 'daily_login_cap'}
    if not reserve(sl.account_login_key(now.date().isoformat()), sl.ACCOUNT_LOGINS_PER_DAY):
        return {**result, 'state': 'refused', 'error': 'account_login_cap'}
    started = clock()
    log_dir = tempfile.mkdtemp(prefix='spark-log-')
    failures = []
    session = None
    try:
        with ys.pfx_from_env(env, failures) as pfx:
            settings = ys.SparkSettings.from_env(env, pfx_path=pfx)
            session = session_factory(settings, log_dir=log_dir)
            with session:
                result['state'] = 'running'
                write({sl.HEARTBEAT_KEY: {'state': 'running', 'at': clock(), 'symbols': 0}})
                misses = 0
                while True:
                    tick = clock()
                    local = _local(clock)
                    if (local.hour, local.minute) >= STOP or tick - started >= MAX_RUN_SECONDS:
                        break
                    wants = sl.active_wants(tick, read(sl.WANT_KEY, {}))
                    docs = {}
                    if wants:
                        quotes, _ = session.watchlist(wants)
                        fetched = clock()
                        docs = {sl.QUOTE_PREFIX + sym: sl.compact(snap, fetched) for sym, snap in quotes.items()}
                    docs[sl.HEARTBEAT_KEY] = {'state': 'running', 'at': clock(), 'symbols': len(wants)}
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
        result['error'] = exc.code
    except Exception as exc:  # Only the type: SDK exception text may hold account data.
        result['state'] = 'failed'
        result['error'] = type(exc).__name__
    finally:
        try:
            write({sl.HEARTBEAT_KEY: {'state': 'stopped', 'at': clock()}})
        except Exception:
            failures.append('heartbeat')
        failures += list(getattr(session, 'cleanup_failures', []) or [])
        shutil.rmtree(log_dir, ignore_errors=True)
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
