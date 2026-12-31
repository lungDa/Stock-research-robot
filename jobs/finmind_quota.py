"""Measure the FinMind token's real quota next to this system's own daily counter (item 07).

FinMind's user_info endpoint (the same one its official client uses for api_usage and
api_usage_limit) returns ``user_count`` (requests counted so far) and ``api_request_limit``.
Our own budget is a self-imposed daily cap (app.services.finmind_budget.DAILY). One sample per run,
kept for 60 samples, so the two can be compared before any cap is changed.

Prints one ``FINMIND_QUOTA`` JSON line with numbers only (public logs): never the token.
Usage: python -m jobs.finmind_quota
"""
import json
import os
import time

URL = 'https://api.web.finmindtrade.com/v2/user_info'
KEY = 'finmind:quota:history'
KEEP = 60
from app.services.finmind_budget import DAILY as OWN_CAP  # noqa: E402


def sample(fetch, own_used, now):
    """One measurement: {'at', 'limit', 'used', 'own_used', 'own_cap'} or {'error': code}."""
    try:
        status, payload = fetch()
    except Exception as exc:   # Only the type: messages may carry the URL with headers.
        return {'at': now, 'error': type(exc).__name__}
    if status != 200 or not isinstance(payload, dict):
        return {'at': now, 'error': f'http_{status}'}
    limit, used = payload.get('api_request_limit'), payload.get('user_count')
    if type(limit) is not int or type(used) is not int or limit < 0 or used < 0:
        return {'at': now, 'error': 'unexpected_fields'}
    return {'at': now, 'limit': limit, 'used': used, 'own_used': own_used, 'own_cap': OWN_CAP}


def own_used(day):
    from app.db import budget_used
    return int(budget_used('finmind:' + day) or 0)


def run(env=None, *, fetch=None, read=None, write=None, used=None, clock=time.time):
    env = os.environ if env is None else env
    token = env.get('FINMIND_TOKEN', '').strip()
    if not token:
        return {'state': 'skipped', 'error': 'no_token'}
    if fetch is None:
        import requests

        def fetch():
            r = requests.get(URL, headers={'Authorization': 'Bearer ' + token}, timeout=(3, 5),
                             allow_redirects=False)
            try:
                return r.status_code, r.json()
            except ValueError:
                return r.status_code, None
    from app.services.freshness import local_now
    day = str(local_now().date())
    try:
        mine = (used or own_used)(day)
    except Exception:
        mine = None
    point = sample(fetch, mine, clock())
    if read is None or write is None:
        from app.db import get, put
        read, write = read or get, write or put
    try:
        history = (read(KEY, {}) or {}).get('samples') or []
        write(KEY, {'samples': (history + [point])[-KEEP:]})
        stored = True
    except Exception:
        stored = False
    return {'state': 'ok' if 'error' not in point else 'failed', 'stored': stored,
            **{k: v for k, v in point.items() if k != 'at'}}


def main():  # pragma: no cover - entry point
    try:
        result = run()
    except Exception as exc:
        result = {'state': 'failed', 'error': type(exc).__name__}
    print('FINMIND_QUOTA ' + json.dumps(result, sort_keys=True), flush=True)


if __name__ == '__main__':
    main()
