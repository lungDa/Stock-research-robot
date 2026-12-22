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


def session_date(now, *, is_session, previous_session=None):
    """Today's session once its 1-minute bars are final, else None.

    Only the same afternoon/evening is fetched: a morning run never logs in
    for the previous session, so the daily login budget stays for today.
    previous_session is kept for call compatibility and not used."""
    today = now.date()
    if is_session(today) and now.time() >= TAIPEI_READY:
        return today
    return None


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
    return list(dict.fromkeys(symbols))   # The fetch cap applies after skipping finished symbols.


ORDER_CODE = __import__('re').compile(r'[0-9]{4,6}[A-Z]?')


def order_symbols(day_iso, read_orders=None, read_intent=None):
    """Symbols with a live order on that session (06: pair simulated with real fills), first.

    Read without the signing key on purpose: the rows only choose which 1-minute bars to fetch,
    nothing here touches orders, the ledger or its checks. Unreadable rows are skipped."""
    import json
    if read_orders is None or read_intent is None:
        from app.trading import live_ledger as ledger
        read_orders = read_orders or ledger.orders_on
        read_intent = read_intent or ledger.get_intent
    out = []
    try:
        orders = read_orders(day_iso)
    except Exception:
        return []
    for o in orders:
        code = str(getattr(o, 'symbol', '') or '')
        if not ORDER_CODE.fullmatch(code):
            continue
        try:
            payload = json.loads(read_intent(o.intent_id).payload)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        market = 'TWO' if payload.get('market') == 'TWO' else 'TW'
        out.append(f'{code}.{market}')
    return list(dict.fromkeys(out))


def missing(symbols, day, get_many):
    """Symbols with no stored summary (or one failing the structural checks) and no final
    short-session record: a stock that traded in too few minutes is not fetched again."""
    keys = {minute.summary_key(day, s): s for s in symbols}
    thin = {minute.thin_key(day, s): s for s in symbols}
    found = {}
    items = list(keys) + list(thin)
    for offset in range(0, len(items), 80):
        found.update(get_many(items[offset:offset + 80]))
    done = {s for k, s in thin.items() if minute.is_thin(found.get(k), day)}
    return [keys[k] for k in keys if not minute.complete(found.get(k), day) and keys[k] not in done]


def _context():
    from app.db import get_many, put_many, reserve_budget, budget_used, init_db
    from app.services.market_recommendations import is_session
    from app.services.freshness import local_now
    init_db()
    return {'get_many': get_many, 'put_many': put_many, 'reserve': reserve_budget, 'used': budget_used,
            'is_session': is_session, 'now': local_now}


def check(ctx=None):
    ctx = ctx or _context()
    day = session_date(ctx['now'](), is_session=ctx['is_session'])
    if day is None:
        return {'needed': False, 'state': 'closed'}
    symbols = list(dict.fromkeys(order_symbols(day.isoformat()) + wanted_symbols()))
    todo = missing(symbols, day.isoformat(), ctx['get_many'])
    # Read-only budget look: no SDK download/login attempt once today's logins
    # are spent (run() still reserves atomically before logging in).
    from app.services import spark_live as sl
    spent = (ctx['used'](f'spark:intraday:login:{day.isoformat()}') >= LOGINS_PER_DAY
             or ctx['used'](sl.account_login_key(day.isoformat())) >= sl.ACCOUNT_LOGINS_PER_DAY)
    result = {'needed': bool(todo) and not spent, 'symbols': len(symbols), 'missing': len(todo)}
    if todo and spent:
        result['state'] = 'login_budget_spent'
    return result


def run(env=None, *, ctx=None, session_factory=None, symbols=None, clock=time.monotonic):
    from app.providers import yuanta_spark as ys
    env = os.environ if env is None else env
    ctx = ctx or _context()
    session_factory = session_factory or ys.SparkSession
    result = {'state': 'failed', 'symbols': 0, 'stored': 0, 'incomplete': 0, 'rejected_bars': 0}
    if env.get('GITHUB_RUN_ATTEMPT', '1') != '1':
        return {**result, 'state': 'refused', 'error': 'rerun_not_allowed'}
    day = session_date(ctx['now'](), is_session=ctx['is_session'])
    if day is None:
        return {**result, 'state': 'closed'}
    # Live-order symbols first, so the fetch cap never drops them (same list as check()).
    wanted = list(dict.fromkeys(order_symbols(day.isoformat()) + wanted_symbols())) if symbols is None else symbols
    all_missing = missing(wanted, day.isoformat(), ctx['get_many'])
    # Symbols already tried today (query failed or bars incomplete) go last,
    # so they cannot use up the login budget for symbols not tried yet.
    failed_key = f'spark:intraday:failed:{day.isoformat()}'
    failed = set((ctx['get_many']([failed_key]).get(failed_key) or {}).get('symbols', []))
    todo = sorted(all_missing, key=lambda s: s in failed)[:MAX_SYMBOLS]
    result.update(symbols=len(wanted), missing=len(all_missing), session=day.isoformat(), last_bar_times={})
    if not todo:
        return {**result, 'state': 'up_to_date'}
    # Each run is one SPARK login. This job's own cap, then the account-wide
    # budget shared with the live-quote watcher (spark_live).
    from app.services import spark_live as sl
    if not ctx['reserve'](f'spark:intraday:login:{day.isoformat()}', LOGINS_PER_DAY):
        return {**result, 'state': 'refused', 'error': 'daily_login_cap'}
    if not ctx['reserve'](sl.account_login_key(day.isoformat()), sl.ACCOUNT_LOGINS_PER_DAY):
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
                for symbol in todo:
                    if clock() - started > MAX_RUN_SECONDS:
                        result['error'] = 'time_budget'
                        break
                    # A failed query closes the SPARK session: let it end the run,
                    # but remember the symbol (database only, never the log).
                    try:
                        bars, rejected = session.kline(symbol, '1m', day, day)
                    except Exception:
                        ctx['put_many']({failed_key: {'symbols': sorted(failed | {symbol})}})
                        raise
                    result['rejected_bars'] += rejected
                    # Time of day of the last bar (no symbol or price): shows how SPARK stamps the close.
                    if bars:
                        stamp = str(bars[-1].get('time', ''))[11:16]
                        stamp = stamp if len(stamp) == 5 and stamp[2] == ':' and stamp.replace(':', '').isdigit() else 'other'
                        result['last_bar_times'][stamp] = result['last_bar_times'].get(stamp, 0) + 1
                    summary, why = minute.summarize_why(bars, day.isoformat())
                    if summary is None:
                        result['incomplete'] += 1
                        reasons = result.setdefault('incomplete_reasons', {})  # Fixed codes, counts only.
                        reasons[why] = reasons.get(why, 0) + 1
                        thin = minute.summarize_thin(bars, day.isoformat()) if why == 'few_bars' else None
                        # Only a clean read is final: rejected provider rows could be what made it short.
                        if thin is not None and not rejected and ctx['now']().time() >= minute.THIN_AFTER:
                            # Final: stored and labelled, never ranked, not fetched again today.
                            thin['fetched_at'] = time.time()
                            ctx['put_many']({minute.thin_key(day.isoformat(), symbol): thin})
                            result['thin_stored'] = result.get('thin_stored', 0) + 1
                            continue
                        failed.add(symbol)
                        ctx['put_many']({failed_key: {'symbols': sorted(failed)}})
                        continue
                    summary['fetched_at'] = time.time()
                    ctx['put_many']({minute.summary_key(day.isoformat(), symbol): summary})
                    result['stored'] += 1
        if not result['stored'] and not result.get('thin_stored'):
            result['state'] = 'failed'
            result.setdefault('error', 'no_complete_session')
        else:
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
        return 1 if 'error' in result else 0
    from jobs.spark_probe import silence_process
    result_fd = silence_process()
    try:
        result = run()
    except Exception as exc:  # Never print SDK exception text.
        result = {'state': 'failed', 'error': type(exc).__name__}
    os.write(result_fd, (json.dumps(result, sort_keys=True) + '\n').encode())
    os.close(result_fd)
    os._exit(0 if result.get('state') in ('ok', 'up_to_date', 'closed') else 1)


if __name__ == '__main__':
    raise SystemExit(main())
