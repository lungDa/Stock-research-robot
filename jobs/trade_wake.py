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


def run(env=None, *, clock=time.time, sleep=time.sleep, is_session=None, has_work=None,
        send=dispatch, alert=None, read=None):
    env = os.environ if env is None else env
    if is_session is None or read is None:
        from app.db import get
        from app.services.trading_calendar import session as calendar_session
        read = read or get
        is_session = is_session or (lambda day: calendar_session(day, read))
    if has_work is None:
        from app.trading.live_executor import needs_run
        has_work = needs_run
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
        send(SELF, env)  # Not there yet: hand over to a fresh run.
        return {'state': 'relayed', 'waited': WAIT_MAX}
    if wait > 0:
        sleep(wait)
    if not has_work(datetime.fromtimestamp(clock(), sl.TAIPEI).date()):
        return {'state': 'nothing'}
    if sl.watcher_alive(clock(), read(sl.HEARTBEAT_KEY, {})):
        return {'state': 'already_running', 'waited': int(clock() - started)}
    send(WATCHER, env)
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
    try:
        result = run(alert=owner_alert(os.environ))
    except Exception:  # Fixed codes only: no URLs, tokens, bodies or exception text.
        result = {'state': 'failed', 'error': 'exception'}
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(0 if result.get('state') in ('nothing', 'relayed', 'already_running', 'started') else 1)


if __name__ == '__main__':
    main()
