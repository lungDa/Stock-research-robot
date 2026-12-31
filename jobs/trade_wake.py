"""Wake the SPARK executor on the next session that has LINE-card order work.

GitHub's cron is not reliable here (runs were seen hours late), so this job is
dispatched by Render when an order is armed and by ``spark-live.yml`` when it
finishes with work left. It sleeps until 08:40 Taipei of the next session
(at most WAIT_MAX per run; if that is not enough it dispatches itself again),
then dispatches ``spark-live.yml`` and checks that the watcher came up. If it
did not, the owner gets a LINE alert. When the watcher failed too late to send
orders but today's orders are not settled yet, it is started once more just for
the after-close settlement (until SETTLE_START). No Yuanta credentials here.

Prints one JSON line with counts and fixed codes only (public logs).
Usage: python -m jobs.trade_wake
"""
import json
import os
import time
from datetime import date, datetime, timedelta, time as clock_time

from app.services import spark_live as sl

WAKE_AT = clock_time(8, 40)
LAST_START = clock_time(13, 20)
SETTLE_START = clock_time(13, 58)   # Later the watcher could not finish before live_executor.SETTLE_BY.
WAIT_MAX = 5 * 3600 + 40 * 60      # The workflow allows 6 h; leave room for setup and the watchdog.
WATCHDOG = 6 * 60                   # Seconds after dispatch to see the watcher's heartbeat.
SELF = 'trade-wake.yml'
SAME_DAY_RESTARTS = 2               # Watcher (re)starts after 08:40 on one day, e.g. after a failed run.
SETTLE_RESTARTS = 2                 # Counted apart: morning restarts never use up the settlement's.
RESTART_DELAY = 120                 # Seconds to wait before such a restart.
WATCHER = 'spark-live.yml'


def next_target(now, is_session, has_work=lambda day: True, horizon=60, has_settle=lambda day: False):
    """08:40 (or now) on the first session day that can still run AND has work, or today when
    only today's settlement is left to do.

    Returns (target, None), (None, 'calendar_unknown') or (None, 'nothing').
    """
    day = now.date()
    for _ in range(horizon):
        state = is_session(day)
        if state is None:
            return None, 'calendar_unknown'
        if state is True and day == now.date() and LAST_START <= now.time() < SETTLE_START and has_settle(day):
            return now, None
        if state is True and (day > now.date() or now.time() < LAST_START) and has_work(day):
            if day > now.date():
                return datetime.combine(day, WAKE_AT, now.tzinfo), None
            return max(now, datetime.combine(day, WAKE_AT, now.tzinfo)), None
        day += timedelta(days=1)
    return None, 'nothing'



def dispatch(workflow, env):  # pragma: no cover - calls GitHub
    from jobs.github_dispatch import post
    status = post(workflow, env)
    if status != 204:
        raise RuntimeError(f'http_{status}')


def keyless_has_work(day):
    """needs_run() without the signing key, which this job does not hold on purpose. The keyed
    check would see every row as changed and start the watcher (and restart it up to the daily
    cap, with a LINE alert) on every session day even with no order work at all (2026-12-22).
    What can be checked keylessly still starts the watcher, whose keyed check alerts the owner:
    a row deleted, added or re-MACed against the manifest. The watcher checks everything with
    the key before it sends anything."""
    from app.trading import live_ledger as ledger
    from app.trading.live_executor import needs_run
    if ledger.unkeyed_problem():
        return True
    return needs_run(day, read_rows=ledger.live_intents())


def alert_work(env):
    """The owner has a LINE price alert (上限／下限) set: the watcher evaluates it during the session."""
    import re
    owner = env.get('TRADE_OWNER_LINE_ID', '').strip()
    if not re.fullmatch(r'U[0-9a-fA-F]{32}', owner):
        return False
    from app.services.accounts import can_use_personal
    from app.services.price_alerts import list_rules
    return bool(can_use_personal(owner)) and any(
        isinstance(rule, dict) and ('upper' in rule or 'lower' in rule) for rule in list_rules(owner).values())


from jobs.github_dispatch import send_retrying  # noqa: E402  (shared; old name kept here)


def run(env=None, *, clock=time.time, sleep=time.sleep, is_session=None, has_work=None, has_settle=None,
        send=dispatch, alert=None, read=None, reserve=None):
    env = os.environ if env is None else env
    if is_session is None or read is None:
        from app.db import get
        from app.services.trading_calendar import session as calendar_session
        read = read or get
        is_session = is_session or (lambda day: calendar_session(day, read))
    if has_work is None:
        try:
            alerts = alert_work(env)   # Same answer for every day: read once.
        except Exception:
            alerts = False             # Order work is still checked; alerts wait for the next wake.
        has_work = lambda day: keyless_has_work(day) or alerts  # noqa: E731
    if has_settle is None:
        from app.trading import live_ledger
        from app.trading.live_executor import needs_settle
        has_settle = lambda day: needs_settle(day, live_ledger.live_intents())  # noqa: E731
    if reserve is None:
        from app.db import reserve_budget as reserve
    now = datetime.fromtimestamp(clock(), sl.TAIPEI)
    started = clock()
    target, why = next_target(now, is_session, has_work, has_settle=has_settle)
    if why == 'calendar_unknown':
        if alert:
            alert('calendar', '下單排程：交易日曆讀不到，之後可能不會自動掛單，請檢查。')
        return {'state': 'failed', 'error': 'calendar_unknown'}
    if target is None:
        return {'state': 'nothing'}
    settle = target.date() == now.date() and now.time() >= LAST_START  # Too late for orders.
    wait = (target - now).total_seconds()
    if wait > WAIT_MAX:
        sleep(WAIT_MAX)
        send_retrying(send, SELF, env, sleep)  # Not there yet: hand over to a fresh run.
        return {'state': 'relayed', 'waited': WAIT_MAX}
    if wait > 0:
        sleep(wait)
    elif sl.watcher_alive(clock(), read(sl.HEARTBEAT_KEY, {})):
        return {'state': 'already_running', 'waited': 0}  # Healthy: no restart slot used.
    else:
        # Started after 08:40 (a late order, or the previous watcher ended early): bounded restarts only,
        # so a watcher that keeps failing cannot loop on logins.
        budget = ('settle', SETTLE_RESTARTS) if settle else ('restart', SAME_DAY_RESTARTS)
        if not reserve(f'trade:wake:{budget[0]}:{now.date().isoformat()}', budget[1]):
            if alert:
                alert(f'restart_cap:{now.date().isoformat()}',
                      '下單排程：元大連線程式今天的自動重啟次數已用完，這次沒有自動重啟，請到元大 App 確認委託。')
            return {'state': 'failed', 'error': 'restart_cap'}
        sleep(RESTART_DELAY)
    if not (has_settle if settle else has_work)(datetime.fromtimestamp(clock(), sl.TAIPEI).date()):
        return {'state': 'nothing'}
    if sl.watcher_alive(clock(), read(sl.HEARTBEAT_KEY, {})):
        return {'state': 'already_running', 'waited': int(clock() - started)}
    send_retrying(send, WATCHER, env, sleep)
    sleep(WATCHDOG)
    if sl.watcher_alive(clock(), read(sl.HEARTBEAT_KEY, {})):
        return {'state': 'started', 'waited': int(clock() - started)}
    if alert:
        alert(f"{'settle_' if settle else ''}watchdog:{target.date().isoformat()}",
              '下單排程：元大連線程式沒有重新啟動，今天的委託可能沒有完成收盤對帳，請到元大 App 確認。' if settle else
              '下單排程：元大連線程式沒有在開盤前啟動，今天的買賣單可能不會送出。請到 GitHub Actions 或元大 App 確認。')
    return {'state': 'watcher_missing', 'waited': int(clock() - started)}


def owner_alert(env):  # pragma: no cover - calls LINE
    def alert(event, text):
        owner = env.get('TRADE_OWNER_LINE_ID', '').strip()
        if owner:
            from jobs.spark_live import line_send
            line_send(owner, text, 'wake:' + event)  # Same event, same retry key: LINE drops repeats.
    return alert


def main():  # pragma: no cover - entry point
    from jobs.spark_probe import silence_process
    result_fd = silence_process()  # Library warnings could carry URLs or data: public logs get the result only.
    try:
        result = run(alert=owner_alert(os.environ))
    except Exception:  # Fixed codes only: no URLs, tokens, bodies or exception text.
        result = {'state': 'failed', 'error': 'exception'}
    os.write(result_fd, (json.dumps(result, sort_keys=True) + '\n').encode())
    os.close(result_fd)
    raise SystemExit(0 if result.get('state') in ('nothing', 'relayed', 'already_running', 'started') else 1)


if __name__ == '__main__':
    main()
