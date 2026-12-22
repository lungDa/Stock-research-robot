"""Wake the SPARK executor on the next session that has LINE-card order work.

GitHub's cron is not reliable here (runs were seen hours late), so this job is
dispatched by Render when an order is armed and by ``spark-live.yml`` when it
finishes with work left. It sleeps until 08:40 Taipei of the next session
(at most WAIT_MAX per run; if that is not enough it dispatches itself again),
then dispatches ``spark-live.yml`` and checks that the watcher came up. If it
did not, the owner gets a LINE alert. No Yuanta credentials here.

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
WAIT_MAX = 5 * 3600 + 40 * 60      # The workflow allows 6 h; leave room for setup and the watchdog.
WATCHDOG = 6 * 60                   # Seconds after dispatch to see the watcher's heartbeat.
SELF = 'trade-wake.yml'
SAME_DAY_RESTARTS = 2               # Watcher (re)starts after 08:40 on one day, e.g. after a failed run.
RESTART_DELAY = 120                 # Seconds to wait before such a restart.
WATCHER = 'spark-live.yml'


def next_target(now, is_session, has_work=lambda day: True, horizon=60):
    """08:40 (or now) on the first session day that can still run AND has work.

    Returns (target, None), (None, 'calendar_unknown') or (None, 'nothing').
    """
    day = now.date()
    for _ in range(horizon):
        state = is_session(day)
        if state is None:
            return None, 'calendar_unknown'
        if state is True and (day > now.date() or now.time() < LAST_START) and has_work(day):
            if day > now.date():
                return datetime.combine(day, WAKE_AT, now.tzinfo), None
            return max(now, datetime.combine(day, WAKE_AT, now.tzinfo)), None
        day += timedelta(days=1)
    return None, 'nothing'



def dispatch(workflow, env):  # pragma: no cover - calls GitHub
    import requests
    token = env.get('GITHUB_TOKEN', '').strip()
    repo = env.get('GITHUB_REPOSITORY', '').strip()
    if not token or not repo:
        raise RuntimeError('not_configured')
    reply = requests.post(f'https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches',
                          json={'ref': 'main'}, timeout=(5, 15),
                          headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                                   'X-GitHub-Api-Version': '2022-11-28'})
    if reply.status_code != 204:
        raise RuntimeError(f'http_{reply.status_code}')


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


def send_retrying(send, workflow, env, sleep, tries=3):
    """Dispatch with bounded retries (5 s, 20 s); raises the last error."""
    for attempt in range(tries):
        try:
            return send(workflow, env)
        except Exception:
            if attempt == tries - 1:
                raise
            sleep(5 * 4 ** attempt)


def run(env=None, *, clock=time.time, sleep=time.sleep, is_session=None, has_work=None,
        send=dispatch, alert=None, read=None, reserve=None):
    env = os.environ if env is None else env
    if is_session is None or read is None:
        from app.db import get
        from app.services.trading_calendar import session as calendar_session
        read = read or get
        is_session = is_session or (lambda day: calendar_session(day, read))
    if has_work is None:
        has_work = keyless_has_work
    if reserve is None:
        from app.db import reserve_budget as reserve
    now = datetime.fromtimestamp(clock(), sl.TAIPEI)
    started = clock()
    target, why = next_target(now, is_session, has_work)
    if why == 'calendar_unknown':
        if alert:
            alert('calendar', '下單排程：交易日曆讀不到，之後可能不會自動掛單，請檢查。')
        return {'state': 'failed', 'error': 'calendar_unknown'}
    if target is None:
        return {'state': 'nothing'}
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
        if not reserve(f'trade:wake:restart:{now.date().isoformat()}', SAME_DAY_RESTARTS):
            if alert:
                alert(f'restart_cap:{now.date().isoformat()}',
                      '下單排程：元大連線程式今天的自動重啟次數已用完，這次沒有自動重啟，請到元大 App 確認委託。')
            return {'state': 'failed', 'error': 'restart_cap'}
        sleep(RESTART_DELAY)
    if not has_work(datetime.fromtimestamp(clock(), sl.TAIPEI).date()):
        return {'state': 'nothing'}
    if sl.watcher_alive(clock(), read(sl.HEARTBEAT_KEY, {})):
        return {'state': 'already_running', 'waited': int(clock() - started)}
    send_retrying(send, WATCHER, env, sleep)
    sleep(WATCHDOG)
    if sl.watcher_alive(clock(), read(sl.HEARTBEAT_KEY, {})):
        return {'state': 'started', 'waited': int(clock() - started)}
    if alert:
        alert(f'watchdog:{target.date().isoformat()}',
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
