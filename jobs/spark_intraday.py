"""Store one session of Yuanta SPARK 1-minute bars for the four-mode report.

Runs on GitHub Actions (workflow ``spark-intraday.yml``) after the Taiwan
close. For the latest completed session it reads GetKLine 1-minute bars for
the watchlist stocks of members who turned the four-mode report on, and
stores a compact session summary per symbol (app.day_trader.intraday). The
report checks each summary against the official close before ranking it.

Logs in only when at least one summary is missing, at most twice a day.
Read-only: places no orders. Prints one JSON line with counts only (no
symbols, prices or account data), because the Actions logs are public.

Usage: python -m jobs.spark_intraday [--check]
  --check  print {"needed": true|false} without logging in (workflow gate).
"""
import argparse
import json
import os
import shutil
import tempfile
import time
from datetime import time as clock_time

from app.day_trader import intraday as minute

TAIPEI_READY = clock_time(13, 45)   # 1-minute bars of the session are final by then.
MAX_SYMBOLS = 60                    # 60 x 1.1 s GetKLine pacing ~ 66 s.
LOGINS_PER_DAY = 2
MAX_RUN_SECONDS = 15 * 60


def session_date(now, *, is_session, previous_session):
    """Latest session whose 1-minute bars are complete at ``now`` (Taipei)."""
    today = now.date()
    if is_session(today) and now.time() >= TAIPEI_READY:
        return today
    return previous_session(today)


def wanted_symbols(read_members=None, read_watches=None, read_prefs=None):
    """Watchlist stocks of members with the four-mode report on (bounded)."""
    from app.services.accounts import member_users, can_use_personal
    from app.services.watchlist import watches
    from app.day_trader.reporting import preferences
    members = (read_members or member_users)()
    prefs = read_prefs or preferences
    lists = read_watches or watches
    symbols = []
    for user in members:
        if not can_use_personal(user) or not prefs(user).get('enabled'):
            continue
        # Same bound as the report: the first 30 Taiwan symbols of each list.
        symbols += [s for s in lists(user) if s.endswith(('.TW', '.TWO'))][:30]
    return list(dict.fromkeys(symbols))[:MAX_SYMBOLS]


def missing(symbols, day, get_many):
    keys = {minute.summary_key(day, s): s for s in symbols}
    found = {}
    items = list(keys)
    for offset in range(0, len(items), 80):
        found.update(get_many(items[offset:offset + 80]))
    return [keys[k] for k in items if not found.get(k)]


def _context():
    from app.db import get_many, put_many, reserve_budget, init_db
    from app.services.market_recommendations import is_session, target_day
    from app.services.freshness import local_now
    init_db()
    return {'get_many': get_many, 'put_many': put_many, 'reserve': reserve_budget,
            'is_session': is_session, 'previous': lambda d: target_day(d, 'morning'),
            'now': local_now}


def check(ctx=None):
    ctx = ctx or _context()
    day = session_date(ctx['now'](), is_session=ctx['is_session'], previous_session=ctx['previous'])
    symbols = wanted_symbols()
    todo = missing(symbols, day.isoformat(), ctx['get_many'])
    return {'needed': bool(todo), 'symbols': len(symbols), 'missing': len(todo)}


def run(env=None, *, ctx=None, session_factory=None, symbols=None, clock=time.monotonic):
    from app.providers import yuanta_spark as ys
    env = os.environ if env is None else env
    ctx = ctx or _context()
    session_factory = session_factory or ys.SparkSession
    result = {'state': 'failed', 'symbols': 0, 'stored': 0, 'incomplete': 0, 'rejected_bars': 0}
    if env.get('GITHUB_RUN_ATTEMPT', '1') != '1':
        return {**result, 'state': 'refused', 'error': 'rerun_not_allowed'}
    day = session_date(ctx['now'](), is_session=ctx['is_session'], previous_session=ctx['previous'])
    wanted = wanted_symbols() if symbols is None else symbols
    todo = missing(wanted, day.isoformat(), ctx['get_many'])
    result.update(symbols=len(wanted), missing=len(todo), session=day.isoformat())
    if not todo:
        return {**result, 'state': 'up_to_date'}
    # Each run is one SPARK login, and the account has a daily login cap.
    if not ctx['reserve'](f'spark:intraday:login:{ctx["now"]().date().isoformat()}', LOGINS_PER_DAY):
        return {**result, 'state': 'refused', 'error': 'daily_login_cap'}
    started = clock()
    log_dir = tempfile.mkdtemp(prefix='spark-log-')
    failures = []
    session = None
    try:
        with ys.pfx_from_env(env, failures) as pfx:
            settings = ys.SparkSettings.from_env(env, pfx_path=pfx)
            session = session_factory(settings, log_dir=log_dir)
            with session:
                for symbol in todo:
                    if clock() - started > MAX_RUN_SECONDS:
                        result['error'] = 'time_budget'
                        break
                    # A failed query closes the SPARK session: let it end the run.
                    bars, rejected = session.kline(symbol, '1m', day, day)
                    result['rejected_bars'] += rejected
                    summary = minute.summarize(bars, day.isoformat())
                    if summary is None:
                        result['incomplete'] += 1
                        continue
                    summary['fetched_at'] = time.time()
                    ctx['put_many']({minute.summary_key(day.isoformat(), symbol): summary})
                    result['stored'] += 1
        result['state'] = 'ok' if 'error' not in result else 'partial'
    except ys.SparkError as exc:
        result['state'] = 'partial' if result['stored'] else 'failed'
        result['error'] = exc.code
    except Exception as exc:  # Only the type: SDK exception text may hold account data.
        result['state'] = 'partial' if result['stored'] else 'failed'
        result['error'] = type(exc).__name__
    finally:
        failures += list(getattr(session, 'cleanup_failures', []) or [])
        shutil.rmtree(log_dir, ignore_errors=True)
        if failures:
            result['cleanup_failed'] = sorted(set(failures))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args(argv)
    if args.check:
        try:
            result = check()
        except Exception as exc:
            result = {'needed': False, 'error': type(exc).__name__}
        print(json.dumps(result, sort_keys=True), flush=True)
        output = os.environ.get('GITHUB_OUTPUT')
        if output:
            with open(output, 'a', encoding='utf-8') as handle:
                handle.write(f"needed={'true' if result.get('needed') else 'false'}\n")
        return 0
    from jobs.spark_probe import silence_process
    result_fd = silence_process()
    try:
        result = run()
    except Exception as exc:  # Never print SDK exception text.
        result = {'state': 'failed', 'error': type(exc).__name__}
    os.write(result_fd, (json.dumps(result, sort_keys=True) + '\n').encode())
    os.close(result_fd)
    os._exit(0 if result.get('state') in ('ok', 'up_to_date') else 1)


if __name__ == '__main__':
    raise SystemExit(main())
