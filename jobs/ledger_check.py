"""Daily keyed check of the live order ledger (ledger-check.yml).

trade-wake.yml has no signing key, so it can only see rows that were deleted,
added or re-MACed. A field changed while its old MAC was kept (say a holding
intent set to done) would then never wake the executor. This job holds the key,
checks every row and the manifest once a day, and alerts the owner on LINE.
Prints a fixed result line only: Actions logs are public.
"""
import json
import os
from datetime import datetime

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


def run(env, snapshot=None, send=None, today=None):
    if len(env.get('TRADE_SIGNING_KEY', '')) < 32:
        return {'state': 'failed', 'error': 'no_key'}
    if snapshot is None:
        from app.trading.live_ledger import snapshot
    problem, intents, orders = snapshot()
    if not problem:
        return {'state': 'ok', 'entry_risk': entry_risk(env, intents, orders, today)}
    owner = env.get('TRADE_OWNER_LINE_ID', '').strip()
    day = (today or datetime.now(TAIPEI).date()).isoformat()
    if owner and send:
        send(owner, ALERT, f'ledger_check:{day}')  # Same day, same retry key: LINE drops repeats.
    return {'state': 'problem', 'problem': problem, 'alerted': bool(owner and send)}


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
