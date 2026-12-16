"""Intraday quotes from Yuanta SPARK, shared through the database.

Render cannot reach the exchange's real-time pages, so the order card asks for
quotes here: it records which symbols it wants and, when no watcher is running,
wakes the GitHub Actions workflow ``spark-live.yml``. That watcher logs in to
SPARK once, polls the watchlist snapshot every few seconds until 13:35 Taipei
and stores the latest quote per symbol. Display only: nothing here places,
checks or changes an order.

No SDK import at module level: Render never loads the SDK.
"""
import logging
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from app.db import acquire_lease, get, put, release_lease, reserve_budget

TAIPEI = ZoneInfo('Asia/Taipei')
WANT_KEY = 'spark:live:want'
HEARTBEAT_KEY = 'spark:live:heartbeat'
DISPATCH_KEY = 'spark:live:dispatch'
QUOTE_PREFIX = 'spark:live:quote:'
WORKFLOW = 'spark-live.yml'
WANT_SECONDS = 20 * 60      # A symbol is watched for 20 minutes after the card last asked for it.
WANT_REFRESH = 60           # Rewrite the want list at most once a minute per symbol.
MAX_SYMBOLS = 50
FRESH_SECONDS = 30          # A stored quote older than this is not shown as live.
HEARTBEAT_STALE = 60
CLOCK_SKEW = 60             # Render and the Actions runner clocks may differ a little.
TICK_MAX_AGE = 300          # The quote itself must be from the last five minutes.
LOGINS_PER_DAY = 5          # Hard cap checked by the watcher itself, before it logs in.
# Account-wide SPARK logins per day for the automated jobs (spark_live up to
# 5, spark_intraday up to 2 after the close). A manual spark-probe run is not
# counted here but still uses one of the broker account's real logins.
ACCOUNT_LOGINS_PER_DAY = 7
START_WAIT = 6 * 60         # After a dispatch, report "starting" this long, then "failed".
DISPATCH_GAP = 10 * 60      # At most one dispatch per 10 minutes...
DISPATCHES_PER_DAY = 4      # ...and four a day: each run is one SPARK login (the account has a daily login cap).
FIRST_START = (8, 45)
LAST_START = (13, 20)
SESSION_OPEN = (9, 0)
SESSION_END = (13, 35)
LOG = logging.getLogger('uvicorn.error')  # Render shows only uvicorn's logger.


def account_login_key(day_iso):
    return f'spark:account:login:{day_iso}'


def symbol(code, market):
    return f'{code}.{market}'


def _clock(now):
    return (now.hour, now.minute)


def _aware(now):
    return now if now.tzinfo else now.replace(tzinfo=TAIPEI)


def active_wants(now_epoch, record=None):
    """Symbols asked for within WANT_SECONDS, newest first, at most MAX_SYMBOLS."""
    record = get(WANT_KEY, {}) if record is None else record
    if not isinstance(record, dict):
        return []
    live = [(at, sym) for sym, at in record.items()
            if isinstance(sym, str) and isinstance(at, (int, float)) and now_epoch - at <= WANT_SECONDS]
    return [sym for _, sym in sorted(live, reverse=True)[:MAX_SYMBOLS]]


def want(code, market, now_epoch=None):
    """Ask the watcher to include this symbol. Lost updates are harmless: the card asks again."""
    now_epoch = time.time() if now_epoch is None else now_epoch
    record = get(WANT_KEY, {})
    record = record if isinstance(record, dict) else {}
    sym = symbol(code, market)
    if now_epoch - record.get(sym, 0) < WANT_REFRESH:
        return
    record[sym] = now_epoch
    keep = set(active_wants(now_epoch, record))
    put(WANT_KEY, {k: v for k, v in record.items() if k in keep})


def watcher_alive(now_epoch, heartbeat=None):
    heartbeat = get(HEARTBEAT_KEY, {}) if heartbeat is None else heartbeat
    return (isinstance(heartbeat, dict) and heartbeat.get('state') == 'running'
            and -CLOCK_SKEW <= now_epoch - heartbeat.get('at', 0) <= HEARTBEAT_STALE)


def _price(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def read_quote(code, market, now):
    """The stored SPARK quote if it is from today's session and was fetched in the last 30 s, else None."""
    record = get(QUOTE_PREFIX + symbol(code, market))
    if not isinstance(record, dict):
        return None
    try:
        fetched = float(record['fetched_epoch'])
        stamp = datetime.fromisoformat(record['quote_time']).astimezone(TAIPEI)
    except (KeyError, TypeError, ValueError):
        return None
    now = _aware(now)
    local = now.astimezone(TAIPEI)
    if not -CLOCK_SKEW <= now.timestamp() - fetched <= FRESH_SECONDS:
        return None
    if not -CLOCK_SKEW <= now.timestamp() - stamp.timestamp() <= TICK_MAX_AGE:
        return None  # An old snapshot re-read every few seconds is still old; a future one is wrong.
    stamp_clock = (stamp.hour, stamp.minute, stamp.second)
    if stamp.date() != local.date() or not SESSION_OPEN + (0,) <= stamp_clock <= SESSION_END + (0,):
        return None
    last, basis = _price(record.get('last')), 'last'
    if last is None:  # No trade yet today: show the best bid instead.
        last, basis = _price(record.get('bid')), 'bid'
    if last is None:
        return None
    high, low = _price(record.get('high')), _price(record.get('low'))
    return {'price': f'{last:.2f}', 'basis': basis, 'time': stamp.strftime('%Y-%m-%d %H:%M:%S'),
            'high': f'{high:.2f}' if high else None, 'low': f'{low:.2f}' if low else None, 'source': 'spark'}


def _dispatch(token, repo, workflow=WORKFLOW):
    import requests
    try:
        reply = requests.post(f'https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches',
                              json={'ref': 'main'}, timeout=(3, 8),
                              headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                                       'X-GitHub-Api-Version': '2022-11-28'})
        LOG.info('spark_live dispatch workflow=%s status=%s', workflow, reply.status_code)
    except Exception as exc:  # Never log the token or the reply body.
        LOG.info('spark_live dispatch error=%s', type(exc).__name__)


def _spawn(target, *args):
    import threading
    threading.Thread(target=target, args=args, daemon=True).start()


def ensure_watcher(now, trading_day, env=None):
    """Return the live-quote state for the card, waking the watcher when needed.

    'live' a watcher is running; 'starting' woken in the last few minutes;
    'failed' woken but never came up; 'closed' outside 08:45-13:20 or not a
    session; 'off' no dispatch token configured; 'limit' today's starts used up.
    """
    env = os.environ if env is None else env
    now = _aware(now)
    now_epoch = now.timestamp()
    if watcher_alive(now_epoch):
        return 'live'
    local = now.astimezone(TAIPEI)
    if not trading_day or _clock(local) >= SESSION_END:
        return 'closed'
    last = get(DISPATCH_KEY, {})
    since = now_epoch - (last.get('at', 0) if isinstance(last, dict) else 0)
    if 0 <= since < START_WAIT:
        return 'starting'  # Woken a moment ago, possibly just before the 13:20 cut-off.
    if not FIRST_START <= _clock(local) <= LAST_START:
        return 'closed'
    token = (env.get('GITHUB_DISPATCH_TOKEN') or '').strip()
    if not token:
        return 'off'
    limit_key = f'{DISPATCH_KEY}:limit:{local.date().isoformat()}'
    if get(limit_key):
        return 'limit'
    if 0 <= since < DISPATCH_GAP:
        return 'failed'
    owner = acquire_lease(DISPATCH_KEY + ':lease', DISPATCH_GAP)
    if not owner:
        return 'starting'  # Another request is dispatching right now.
    if watcher_alive(time.time()):  # It came up while we were deciding.
        release_lease(DISPATCH_KEY + ':lease', owner)
        return 'live'
    if not reserve_budget(f'{DISPATCH_KEY}:{local.date().isoformat()}', DISPATCHES_PER_DAY):
        put(limit_key, True)
        release_lease(DISPATCH_KEY + ':lease', owner)
        return 'limit'
    put(DISPATCH_KEY, {'at': now_epoch})
    _spawn(_dispatch, token, env.get('GITHUB_DISPATCH_REPO') or 'lungDa/Stock-research-robot')
    return 'starting'


def compact(snapshot, fetched_epoch):
    """What the card needs from one watchlist snapshot; prices as text."""
    out = {'fetched_epoch': fetched_epoch, 'quote_time': snapshot['quote_time']}
    for name in ('last', 'bid', 'ask', 'high', 'low', 'open', 'previous_close'):
        value = snapshot.get(name)
        out[name] = f'{value:.2f}' if isinstance(value, (int, float)) and value > 0 else None
    return out
