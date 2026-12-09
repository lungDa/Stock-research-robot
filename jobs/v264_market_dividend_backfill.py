"""V2.6.4 bounded whole-market paid-dividend backfill.

Only the independently verified TWSE/TPEx ordinary-stock snapshot is eligible.
The existing MOPS worker owns source budgets, retries, and per-year checkpoints.
"""
import bisect
import hashlib
import json
import time
from app.db import get, init_db, put
from jobs.refresh_cash_dividends import run as refresh

SNAPSHOT_TTL = 8 * 86400
BATCH_SIZE = 20
CURSOR_KEY = 'v264:cash_dividends:cursor'
PROGRESS_KEY = 'v264:cash_dividends:progress'


def verified_symbols(snapshot, audit, now=None):
    now = time.time() if now is None else now
    if not isinstance(snapshot, dict) or not isinstance(audit, dict):
        return []
    stamp = snapshot.get('at')
    if (type(stamp) not in (int, float) or not 0 <= now - stamp <= SNAPSHOT_TTL
            or snapshot.get('verified') is not True
            or audit.get('verified') is not True
            or audit.get('scope') != 'TW_TWO_ORDINARY_STOCKS'
            or audit.get('at') != stamp):
        return []
    import re
    symbols = snapshot.get('symbols')
    if not isinstance(symbols, list) or not symbols:
        return []
    if len(set(symbols)) != len(symbols) or len(symbols) != audit.get('stock_count'):
        return []
    if not all(isinstance(s, str) and re.fullmatch(r'\d{4}\.(TW|TWO)', s) for s in symbols):
        return []
    return sorted(symbols)


def universe_id(symbols):
    """Identity of the symbol set, independent of the audit timestamp."""
    return hashlib.sha256('\n'.join(symbols).encode()).hexdigest()


def resume_offset(saved, symbols, snapshot_at):
    """Continue the cursor while the verified symbol set is unchanged.

    The universe audit rewrites its timestamp on every run, so the timestamp
    alone must not reset the cursor. If the set changed, resume at the first
    symbol after the last one handed to the worker instead of restarting.
    """
    if not isinstance(saved, dict) or not symbols:
        return 0
    offset = saved.get('offset', 0)
    if type(offset) is not int or offset < 0:
        offset = 0
    if saved.get('universe_id') == universe_id(symbols) or saved.get('snapshot_at') == snapshot_at:
        return offset % len(symbols)
    marker = saved.get('next_symbol')
    if isinstance(marker, str) and marker:
        return bisect.bisect_left(symbols, marker) % len(symbols)
    return 0


def run():
    init_db()
    now = time.time()
    snapshot = get('v26:universe:verified_symbols', {})
    audit = get('v26:universe:audit', {})
    symbols = verified_symbols(snapshot, audit, now)
    if not symbols:
        result = {'state': 'blocked_unverified_universe', 'at': now,
                  'reason': '官方上市上櫃普通股母體尚未完成有效期內的完整核對',
                  'requests': 0, 'processed': 0}
        put(PROGRESS_KEY, result)
        return result

    from app.db import leased
    with leased('v264:market:cursor', seconds=160) as owned:
        if not owned:
            return {'state': 'busy', 'requests': 0, 'processed': 0}
        saved = get(CURSOR_KEY, {})
        offset = resume_offset(saved, symbols, snapshot['at'])
        batch = symbols[offset:offset + BATCH_SIZE]
        if not batch:
            offset = 0
            batch = symbols[:BATCH_SIZE]
        outcome = refresh(symbols=batch, years=5, max_requests=4)
        state = outcome.get('state')
        # Do not skip a batch that could not run because of cooldown or lease.
        # Nor one cut short by the daily source quota or the time budget.
        advanced = (state not in ('busy', 'cooldown', 'failed', 'limited')
                    and outcome.get('stop_reason') not in ('source_quota', 'time_limit'))
        next_offset = (offset + len(batch)) % len(symbols) if advanced else offset
        if advanced:
            put(CURSOR_KEY, {'offset': next_offset, 'snapshot_at': snapshot['at'],
                             'universe_id': universe_id(symbols),
                             'next_symbol': symbols[next_offset],
                             'updated_at': time.time()})
        result = {'state': state, 'at': time.time(), 'snapshot_at': snapshot['at'],
                  'universe_count': len(symbols), 'batch_count': len(batch),
                  'cursor_before': offset, 'cursor_after': next_offset,
                  'cycle_completed': bool(advanced and next_offset == 0),
                  'requests': outcome.get('cash_requests', 0),
                  'updated_fields': outcome.get('updated_fields', 0),
                  'failed_feeds': outcome.get('failed_feeds', 0),
                  'advanced': advanced,
                  'stop_reason': outcome.get('stop_reason'),
                  'note': '游標輪詢不代表五年資料已補齊；逐年度仍以來源證明稽核為準'}
        put(PROGRESS_KEY, result)
        return result


if __name__ == '__main__':
    result = run()
    print(json.dumps(result, ensure_ascii=False))
    if result.get('state') == 'blocked_unverified_universe':
        raise SystemExit(2)
