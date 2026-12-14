"""Temporary probe: validate today's LINE payloads with LINE's validate API (sends nothing)."""
import requests
from app.config import settings
from app.db import init_db, get
from app.services.accounts import member_users, can_use_personal
from app.services.freshness import local_now
from app.services.watchlist import subscribed, watches
from app.services import assistant
from jobs import recommend, watch_digest


def as_messages(payload):
    if isinstance(payload, str):
        return [{'type': 'text', 'text': payload[:4900]}]
    if isinstance(payload, dict):
        return [payload]
    return payload


def validate(label, payload):
    msgs = as_messages(payload)
    kinds = [m.get('type') for m in msgs]
    r = requests.post('https://api.line.me/v2/bot/message/validate/push',
                      json={'messages': msgs},
                      headers={'Authorization': 'Bearer ' + settings.line_token}, timeout=10)
    print({'report': label, 'kinds': kinds, 'http_status': r.status_code,
           'body': r.text[:1500] if r.status_code != 200 else ''}, flush=True)
    return r.status_code == 200


def main():
    init_db()
    ok = True
    day = local_now().date()
    users = [u for u in member_users() if can_use_personal(u)]
    for i, user in enumerate(users):
        report = get('recommendations:preview:' + user)
        if report:
            ok &= validate(f'top10#{i}', recommend.ranking_payload(report, settings.public_app_url))
        try:
            from app.day_trader.reporting import refresh_cached, summary
            four = refresh_cached(user, str(report['target_date'])) if report else None
            if four and any(four['rankings'].values()):
                p = recommend.four_payload(four, summary)
                if p:
                    ok &= validate(f'four#{i}', p)
        except Exception as exc:
            print({'report': f'four#{i}', 'build_error': type(exc).__name__}, flush=True)
            ok = False
    for i, user in enumerate(subscribed()):
        symbols = watches(user)
        if symbols:
            rows = {r['symbol']: r for r in assistant.personal_ratings(user)}
            ok &= validate(f'watch#{i}', watch_digest.payload(user, day, symbols, rows))
    print({'all_valid': ok})
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
