"""One bounded public health check, allowing time for a free instance to start.

A free Render instance that is waking up answers HTTP 429 (or 502/503/504), or a
timeout / connection error (2026-12-20/21: 13 of the last 100 runs failed this way).
The edge 429 comes back at once, so the time budget, not a small attempt count, must
bound the retries: 2026-12-22 10:23 four instant 429s used only 30 s of a cold start
that took 90 s (request 02:23:50Z, server up 02:25:20Z).
/health retries those; /ready (which queries the database) retries only an edge 429.
At most MAX_ATTEMPTS requests inside BUDGET_SECONDS, enforced by a hard timer when
run as a script; anything else fails at once with fixed text.
"""
import argparse
import json
import os
import socket
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

DEFAULT_URL = 'https://stock-research-robot.onrender.com/health'
MAX_BYTES = 16 * 1024
BUDGET_SECONDS = 150          # All attempts together; the workflow step allows 3 minutes.
FIRST_TIMEOUT = 65            # A cold start usually answers within a minute.
MIN_ATTEMPT_SECONDS = 10      # Not worth another request with less time than this left.
MAX_ATTEMPTS = 12            # Safety cap; BUDGET_SECONDS is the real bound (5+10+15x... s waits).
RETRY_STATUSES = frozenset({429, 502, 503, 504})
MIN_WAIT, MAX_WAIT = 2, 15    # Bounds on Retry-After / back-off between attempts.


class HealthCheckFailed(RuntimeError):
    """Fixed wording only: nothing from the remote side reaches the public log."""


def checked_url(value):
    value = value.strip() or DEFAULT_URL
    parts = urlsplit(value)
    if (parts.scheme != 'https' or not parts.hostname
            or not parts.hostname.endswith('.onrender.com')
            or parts.username or parts.password or parts.port not in (None, 443)
            or parts.path != '/health' or parts.query or parts.fragment):
        raise ValueError('RENDER_HEALTH_URL must be an HTTPS onrender.com /health URL')
    return value


def _retry_wait(error, attempt):
    try:
        asked = int(error.headers.get('Retry-After', '')) if isinstance(error, HTTPError) else None
    except (TypeError, ValueError):
        asked = None
    return max(MIN_WAIT, min(MAX_WAIT, asked if asked is not None else 5 * attempt))


def _waking(error, readiness):
    """True for answers a waking free instance gives. /ready reaches the database, so only
    an edge 429 (the app never ran) is retried there; its 5xx may mean the database is down."""
    if isinstance(error, HTTPError):
        return error.code == 429 if readiness else error.code in RETRY_STATUSES
    if isinstance(error, URLError):
        error = error.reason
    return isinstance(error, (TimeoutError, socket.timeout, ConnectionError)) and not readiness


def _fetch(request, timeout):
    """Headers and body in one attempt, both under the same socket timeout."""
    with urlopen(request, timeout=timeout) as response:
        if response.status != 200:
            raise HealthCheckFailed('Render health did not return HTTP 200')
        return response.read(MAX_BYTES + 1)


def _body(request, started, sleep, readiness, stats=None):
    """Fetch with bounded retries of waking-up answers; returns (body, attempts)."""
    stats = {} if stats is None else stats
    attempt = 0
    while True:
        attempt += 1
        left = BUDGET_SECONDS - (time.monotonic() - started)
        if left < MIN_ATTEMPT_SECONDS:
            raise HealthCheckFailed('Render health budget used up')
        stats['attempts'] = attempt   # Only requests actually sent.
        try:
            body = _fetch(request, min(FIRST_TIMEOUT, left))
        except HealthCheckFailed:
            raise
        except Exception as error:
            label = f'HTTP {error.code}' if isinstance(error, HTTPError) else 'timeout or connection error'
            wait = _retry_wait(error, attempt)
            left = BUDGET_SECONDS - (time.monotonic() - started)
            if not _waking(error, readiness) or attempt >= MAX_ATTEMPTS or left - wait < MIN_ATTEMPT_SECONDS:
                raise HealthCheckFailed(f'Render health failed ({label}) after {attempt} attempt(s)') from None
            print(f'Render is waking up ({label}); retrying in {wait}s.')
            sleep(wait)
            continue
        if time.monotonic() - started > BUDGET_SECONDS:
            raise HealthCheckFailed('Render health answered after the time budget')
        return body, attempt


def check(url, *, readiness=False, sleep=time.sleep, stats=None):
    if readiness:
        url = url.removesuffix('/health') + '/ready'
    started = time.monotonic()
    request = Request(url, headers={'Accept': 'application/json',
                                   'User-Agent': 'Stock-Lighthouse-Health-Check/1.0'})
    body, attempts = _body(request, started, sleep, readiness, stats)
    if len(body) > MAX_BYTES:
        raise RuntimeError('Render health response exceeded 16 KiB budget')
    payload = json.loads(body)
    if not isinstance(payload, dict) or payload.get('status') != 'ok':
        raise RuntimeError('Render health JSON did not confirm status=ok')
    if readiness and payload.get('database') != 'ok':
        raise RuntimeError('Render readiness JSON did not confirm database=ok')
    if stats is not None and type(payload.get('database_ms')) is int and 0 <= payload['database_ms'] < 600000:
        stats['database_ms'] = payload['database_ms']
    if stats is not None and type(payload.get('rss_mb')) is int and 0 <= payload['rss_mb'] < 100000:
        stats['rss_mb'] = payload['rss_mb']   # Render process memory, for scripts/stability_report.py
    endpoint = '/ready' if readiness else '/health'
    print(f'Confirmed Render {endpoint}: HTTP 200 and status=ok.')
    print(f'Render health response time: {time.monotonic()-started:.2f}s'
          f'{f" after {attempts} attempts" if attempts > 1 else ""}. LINE delivery is not verified by this check.')


def result_line(ok, stats, elapsed, reason):
    """One fixed-shape JSON line per run for success-rate statistics (scripts/render_health_stats.py).
    Fixed fields only: no URL, no reply text."""
    return json.dumps({'schema': 1, 'ok': ok, 'attempts': int(stats.get('attempts', 0)),
                       'elapsed_ms': int(elapsed * 1000), 'reason': reason,
                       **({'database_ms': stats['database_ms']} if 'database_ms' in stats else {}),
                       **({'rss_mb': stats['rss_mb']} if 'rss_mb' in stats else {})}, sort_keys=True)


def _reason(exc):
    text = str(exc)
    for code in ('budget', 'HTTP 429', 'HTTP 502', 'HTTP 503', 'HTTP 504', 'timeout or connection'):
        if code in text:
            return {'budget': 'budget', 'timeout or connection': 'timeout'}.get(code, code.replace('HTTP ', 'http_'))
    return 'other'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ready', action='store_true', help='Verify database connectivity')
    args = parser.parse_args()
    import signal

    def out_of_time(signum, frame):
        raise HealthCheckFailed('Render health budget used up')
    # Hard stop for the whole check: socket timeouts alone cannot bound a slow trickle.
    signal.signal(signal.SIGALRM, out_of_time)
    signal.setitimer(signal.ITIMER_REAL, BUDGET_SECONDS)
    stats, began = {}, time.monotonic()
    try:
        check(checked_url(os.getenv('RENDER_HEALTH_URL', '')), readiness=args.ready, stats=stats)
    except HealthCheckFailed as exc:
        signal.setitimer(signal.ITIMER_REAL, 0)
        print(f'::error::{exc}')
        print('RENDER_HEALTH_RESULT ' + result_line(False, stats, time.monotonic() - began, _reason(exc)), flush=True)
        raise SystemExit(1)
    except Exception:
        signal.setitimer(signal.ITIMER_REAL, 0)
        print('RENDER_HEALTH_RESULT ' + result_line(False, stats, time.monotonic() - began, 'other'), flush=True)
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    print('RENDER_HEALTH_RESULT ' + result_line(True, stats, time.monotonic() - began, 'ok'), flush=True)

