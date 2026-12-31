"""Daily keyed check of the live order ledger (ledger-check.yml).

trade-wake.yml has no signing key, so it can only see rows that were deleted,
added or re-MACed. A field changed while its old MAC was kept (say a holding
intent set to done) would then never wake the executor. This job holds the key,
checks every row and the manifest once a day, and alerts the owner on LINE.
Prints a fixed result line only: Actions logs are public.
"""
import json
import os
from datetime import date, datetime

from app.services.freshness import TAIPEI

ALERT = "下單紀錄每日檢查：紀錄被改動或缺少，系統已停止所有自動下單。請到元大 App 確認委託與庫存，並通知維護。"


def entry_risk(env, intents, orders, today=None, gate=None):
    """Today's entry-risk verdict as the executor would reach it (codes only, read only): daily
    evidence that the gate is evaluated in production even on days with no buy to send."""
    from app.trading.live_entry_gate import enforce_setting
    if gate is None:
        from app.trading.live_entry_gate import gate
    enforced, valid = enforce_setting(env)
    day = today or datetime.now(TAIPEI).date()
    verdict = gate((intents, orders), env.get('TRADE_OWNER_LINE_ID', '').strip(), day,
                   env.get('TRADE_SIGNING_KEY', ''))
    return {'enforced': enforced, 'setting_valid': valid, 'would_block': bool(verdict.get('blocked')),
            'reasons': list(verdict.get('reasons') or [])}


CERT_DAYS = (30, 14, 7, 3, 1, 0)   # Remind once when this many days or fewer are left; daily once expired.


def certificate(owner, send, today, read=None, write=None):
    """Remind the owner before the Yuanta certificate expires (then no login, order or cancel works).
    The day comes from jobs.spark_live, which holds the certificate; this job never sees it.
    Returns a fixed word only: the log is public."""
    from app.providers.yuanta_spark import CERT_KEY
    if read is None or write is None:
        from app import db
        read, write = read or db.get, write or db.put
    record = read(CERT_KEY, None)
    if isinstance(record, dict) and record.get('not_after') == '':
        if owner and send and read(CERT_KEY + ':reminded', None) != 'unreadable':
            send(owner, '讀不到元大下單憑證的到期日，系統無法提醒到期。請自行在元大確認憑證有效期限。', 'cert:unreadable')
            write(CERT_KEY + ':reminded', 'unreadable')
        return 'unreadable'
    try:
        last = date.fromisoformat(record['not_after'])
    except (TypeError, KeyError, ValueError):
        return 'unknown'
    left = (last - today).days
    step = 'expired' if left < 0 else next((str(d) for d in sorted(CERT_DAYS) if left <= d), '')
    if not step:
        return 'ok'
    mark = f"{last.isoformat()}:{today.isoformat() if step == 'expired' else step}"
    if read(CERT_KEY + ':reminded', None) == mark:
        return 'reminded'
    if not (owner and send):
        return 'no_owner'
    when = f'已在 {last} 到期' if left < 0 else f'{last} 到期（剩 {left} 天）'
    send(owner, f'元大下單憑證{when}。到期後系統無法登入元大，不能送單、撤單和對帳。'
                '請在元大更新憑證，再更新 GitHub 的 YUANTA_SPARK_PFX_B64 與 YUANTA_SPARK_PFX_PASSWORD。',
         f'cert:{mark}')
    write(CERT_KEY + ':reminded', mark)   # Only after LINE took it: a failed push is tried tomorrow.
    return 'reminded'


def late_notices(send, limit=20):
    """Order notices still waiting after the executor ended (LINE was down at the close and no
    later run was needed). Returns how many went out."""
    from app.trading import live_ledger as ledger
    done = failed = 0
    for notice in ledger.pending_notices(limit):
        when = datetime.fromtimestamp(notice.created_at, TAIPEI).strftime('%m/%d %H:%M')
        try:
            send(notice.owner, f'（延遲通知，原時間 {when}）{notice.text}', notice.event_id)
        except Exception:
            ledger.mark_notice(notice.event_id, False)
            failed += 1
            if failed >= 3:
                break  # LINE is still down: tomorrow's check tries again.
            continue
        ledger.mark_notice(notice.event_id, True)
        done += 1
    return done


def run(env, snapshot=None, send=None, today=None, cert=certificate):
    if len(env.get('TRADE_SIGNING_KEY', '')) < 32:
        return {'state': 'failed', 'error': 'no_key'}
    if snapshot is None:
        from app.trading.live_ledger import snapshot
    owner = env.get('TRADE_OWNER_LINE_ID', '').strip()
    try:
        cert_state = cert(owner, send, today or datetime.now(TAIPEI).date())
    except Exception:  # The reminder never hides the ledger result.
        cert_state = 'error'
    if send:
        try:
            late_notices(send)
        except Exception:
            pass
    problem, intents, orders = snapshot()
    if not problem:
        return {'state': 'ok', 'entry_risk': entry_risk(env, intents, orders, today), 'certificate': cert_state}
    day = (today or datetime.now(TAIPEI).date()).isoformat()
    if owner and send:
        send(owner, ALERT, f'ledger_check:{day}')  # Same day, same retry key: LINE drops repeats.
    return {'state': 'problem', 'problem': problem, 'alerted': bool(owner and send), 'certificate': cert_state}


def main():  # pragma: no cover - entry point
    from jobs.spark_live import line_send
    from jobs.spark_probe import silence_process
    result_fd = silence_process()
    try:
        result = run(os.environ, send=line_send)
    except Exception:  # Fixed codes only.
        result = {'state': 'failed', 'error': 'exception'}
    os.write(result_fd, (json.dumps(result, sort_keys=True) + '\n').encode())
    os.close(result_fd)
    raise SystemExit(0 if result.get('state') == 'ok' else 1)


if __name__ == '__main__':
    main()
