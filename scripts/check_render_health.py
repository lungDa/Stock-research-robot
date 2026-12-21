"""One bounded public health check, allowing time for a free instance to start.

A free Render instance that is waking up answers HTTP 429 (or a 5xx) or holds the
request past the read timeout (2026-12-20/21: 13 of the last 100 runs failed this
way). Those answers are retried within one overall budget; anything else fails at once.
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
RETRY_STATUSES = frozenset({429, 502, 503, 504})
MAX_WAIT = 15                 # Cap on Retry-After / back-off between attempts.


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
    return min(MAX_WAIT, asked if asked is not None and asked >= 0 else 5 * attempt)


def _transient(error):
    if isinstance(error, HTTPError):
        return error.code in RETRY_STATUSES
    if isinstance(error, URLError):
        return isinstance(error.reason, (TimeoutError, socket.timeout, ConnectionError))
    return isinstance(error, (TimeoutError, socket.timeout, ConnectionError))


def _open(request, started, sleep):
    """urlopen with bounded retries of waking-up answers; returns (response, attempts)."""
    attempt = 0
    while True:
        attempt += 1
        left = BUDGET_SECONDS - (time.monotonic() - started)
        try:
            return urlopen(request, timeout=max(1, min(FIRST_TIMEOUT, left))), attempt
        except Exception as error:
            if not _transient(error):
                raise
            wait = _retry_wait(error, attempt)
            left = BUDGET_SECONDS - (time.monotonic() - started)
            if left - wait < MIN_ATTEMPT_SECONDS:
                raise
            label = f'HTTP {error.code}' if isinstance(error, HTTPError) else 'timeout or connection error'
            print(f'Render is waking up ({label}); retrying in {wait}s.')
            sleep(wait)


def check(url, *, readiness=False, sleep=time.sleep):
    if readiness:
        url = url.removesuffix('/health') + '/ready'
    started = time.monotonic()
    request = Request(url, headers={'Accept': 'application/json',
                                   'User-Agent': 'Stock-Lighthouse-Health-Check/1.0'})
    response, attempts = _open(request, started, sleep)
    with response:
        if response.status != 200:
            raise RuntimeError('Render health did not return HTTP 200')
        body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise RuntimeError('Render health response exceeded 16 KiB budget')
    payload = json.loads(body)
    if not isinstance(payload, dict) or payload.get('status') != 'ok':
        raise RuntimeError('Render health JSON did not confirm status=ok')
    if readiness and payload.get('database') != 'ok':
        raise RuntimeError('Render readiness JSON did not confirm database=ok')
    endpoint = '/ready' if readiness else '/health'
    print(f'Confirmed Render {endpoint}: HTTP 200 and status=ok.')
    print(f'Render health response time: {time.monotonic()-started:.2f}s'
          f'{f" after {attempts} attempts" if attempts > 1 else ""}. LINE delivery is not verified by this check.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ready', action='store_true', help='Verify database connectivity')
    args = parser.parse_args()
    check(checked_url(os.getenv('RENDER_HEALTH_URL', '')), readiness=args.ready)

