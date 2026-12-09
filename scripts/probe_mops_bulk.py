"""Read-only reachability probe for MOPS all-market summary reports.

Prints status, size and whether the WAF security page was returned. It never
writes to the database.
"""
import json, time
import requests

HEADERS = {'User-Agent': 'Stock-Lighthouse/2.0', 'Accept': 'text/html'}
BASE = 'https://mopsov.twse.com.tw'
FORM = {'encodeURIComponent': '1', 'step': '1', 'firstin': '1', 'off': '1', 'isQuery': 'Y'}
CASES = [
    ('t163sb04', '/mops/web/ajax_t163sb04', {**FORM, 'TYPEK': 'sii', 'year': '113', 'season': '04'}),
    ('t51sb02', '/mops/web/ajax_t51sb02', {**FORM, 'TYPEK': 'otc', 'year': '113'}),
    ('t163sb20', '/mops/web/ajax_t163sb20', {**FORM, 'TYPEK': 'otc', 'year': '113', 'season': '04'}),
    ('t05st09sub', '/server-java/t05st09sub', {'step': '1', 'TYPEK': 'sii', 'YEAR': '113', 'first': '', 'qryType': '1'}),
]


def main():
    out = []
    for name, path, data in CASES:
        started = time.monotonic()
        try:
            r = requests.post(BASE + path, data=data, headers=HEADERS, timeout=(5, 40))
            body = r.content
            out.append({'case': name, 'status': r.status_code, 'bytes': len(body),
                        'blocked': b'FOR SECURITY REASONS' in body,
                        'rows': body.count(b'<tr'), 'seconds': round(time.monotonic() - started, 1)})
        except requests.RequestException as exc:
            out.append({'case': name, 'error': type(exc).__name__, 'detail': str(exc)[:160]})
        time.sleep(3)
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
