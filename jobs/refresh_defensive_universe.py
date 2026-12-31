"""Advance the adjusted-history backfill through the verified Taiwan universe."""
import json

from app.db import document_keys_with_prefix, get, init_db, leased, put
from app.services.freshness import local_now
from jobs import refresh_defensive_history

CURSOR = 'defensive:universe_backfill_cursor'
# A failed symbol used to wait a whole lap of the universe (~2,000 symbols at ~2 per run, months)
# before it was looked at again, so a fix for its failure was never checked. Each run now retries
# the longest-waiting failed symbol whose last try is RETRY_EVERY old, next to one new symbol.
# The per-feed back-off inside refresh_defensive_history (1/6/24/72 h) still decides whether a
# source request is made; a symbol still cooling ends as 'cooldown' without one.
RETRY = 'defensive:universe_backfill_retry'
RETRY_EVERY = 6 * 3600
# A contract failure (the rows or events fail a check) gives the same answer until the checks
# change or the source corrects its data: it is retried when RULES changes, or after a week.
# Bump RULES with any change to the adjustment checks (corporate_actions.adjust, assemble).
RULES = 'closure_moves_v1'
CONTRACT_RETRY_EVERY = 7 * 86400
# With this many retries due, every third run spends both slots on retries.
BACKLOG = 4
# No size cap: entries are filtered to the verified universe (~2,000 small records at most), and
# dropping one would send it back to waiting a whole lap.


def run(now=None):
    now = now or local_now()
    init_db()
    with leased(CURSOR + ':worker', 180) as acquired:
        if not acquired:
            return {'state': 'busy'}
        catalog = get('v26:universe:verified_symbols', {})
        if catalog.get('verified') is not True or not 0 <= now.timestamp() - catalog.get('at', 0) <= 48 * 3600:
            return {'state': 'universe_unverified'}
        # TSMC is refreshed separately as a risk benchmark.
        symbols = sorted(set(catalog.get('symbols', [])) - {'2330.TW'})
        if not symbols:
            return {'state': 'universe_empty'}
        stamp = now.timestamp()
        last = get(CURSOR, {}).get('last_symbol', '')
        stored = get(RETRY)
        if stored is None:
            # First run with the queue: symbols this lap already passed that have no adjusted
            # history were skipped by a failure (or a cool-down). One keys-only read, once.
            # A stale adjusted document left by a later failed refresh is not found here; such a
            # symbol enters the queue the next time it fails.
            done = set(document_keys_with_prefix(refresh_defensive_history.PREFIX, limit=len(symbols) + 100))
            stored = {'symbols': {symbol: {'since': 0, 'tried': 0} for symbol in symbols
                                  if symbol <= last and refresh_defensive_history.PREFIX + symbol not in done}}
            put(RETRY, {**stored, 'seeded_at': now.isoformat()})
        listed = stored.get('symbols') or {}
        retries = {symbol: entry for symbol, entry in listed.items()
                   if symbol in symbols and isinstance(entry, dict)}
        changed = len(retries) != len(listed)   # Symbols that left the universe are dropped.
        def is_due(entry):
            if entry.get('rules') == RULES:   # failed a contract check under the current rules
                return stamp - entry.get('tried', 0) >= CONTRACT_RETRY_EVERY
            return stamp - entry.get('tried', 0) >= RETRY_EVERY
        due = sorted((entry.get('tried', 0), symbol) for symbol, entry in retries.items() if is_due(entry))
        retry = due[0][1] if due else None
        turn = (stored.get('turn', 0) + 1) % 3
        double = bool(turn == 0 and len(due) >= BACKLOG)
        extra = due[1][1] if double else None
        # A contract failure still waiting is not picked up as a new symbol when the lap wraps.
        skip = {s for s in (retry, extra) if s} | {s for s, e in retries.items()
                                                    if e.get('rules') == RULES and not is_due(e)}
        retried = {s for s in (retry, extra) if s}
        fresh = [symbol for symbol in symbols if symbol > last and symbol not in skip]
        if not fresh:
            fresh = [symbol for symbol in symbols if symbol not in skip]
        # New symbol first, unless the last run starved one side with a budget stop (which ends
        # the call there): then that side goes first. A run with no budget left at all keeps the
        # order, so neither side can be starved for good.
        retry_first = bool(retry and stored.get('first') == 'retry')
        if double:
            batch = [retry, extra]
        else:
            batch = ([retry] if retry_first else []) + fresh[:1 if retry else 2] + ([retry] if retry and not retry_first else [])
        if not batch:
            return {'state': 'idle', 'universe': len(symbols), 'retry_queue': len(retries)}
        result = refresh_defensive_history.run(batch)
        statuses = result.get('symbols', {})
        advanced = []
        for symbol in (s for s in batch if s not in retried):
            status = statuses.get(symbol, {}).get('state')
            if status not in ('cached', 'updated', 'cooldown', 'failed'):
                break
            advanced.append(symbol)
        if advanced:
            put(CURSOR, {'last_symbol': advanced[-1], 'checked_at': now.isoformat()})
        for symbol in batch:
            status = statuses.get(symbol, {}).get('state')
            if status in ('cached', 'updated'):
                if symbol in retries:
                    del retries[symbol]
                    changed = True
            elif status in ('failed', 'cooldown') or (symbol in retried and status not in (None, 'budget')):
                # A new symbol passed by while failing or cooling (a shared FinMind cool-down can
                # pass many), or a retry that did some work without finishing ('backfilling'):
                # look again in RETRY_EVERY. A budget stop leaves the retry due at once.
                first = (retries.get(symbol) or {}).get('since', stamp)
                contract = status == 'failed' and statuses.get(symbol, {}).get('error_code') == 'contract'
                retries[symbol] = {'since': first, 'tried': stamp, **({'rules': RULES} if contract else {})}
                changed = True
        first = stored.get('first', 'fresh')
        def starved(symbol):   # No turn at all: never reached, or stopped before any request.
            status = statuses.get(symbol, {})
            return status.get('state') in (None, 'budget') and not status.get('requests')
        if retry and not double and not starved(batch[0]):
            # The side that went first got its turn: the other side goes first next time only
            # if it was starved; otherwise back to the usual order (new symbol first).
            first = ('fresh' if retry_first else 'retry') if starved(batch[-1]) else 'fresh'
        if first != stored.get('first', 'fresh') or turn != stored.get('turn', 0):
            changed = True
        if changed:
            put(RETRY, {'symbols': retries, 'checked_at': now.isoformat(), 'turn': turn,
                        **({'first': first} if first != 'fresh' else {})})
        # retried / retried_extra name the symbols put in the batch; whether each got a request
        # is in batch.symbols (a budget stop can end the call before the second one).
        waiting = sum(1 for entry in retries.values() if entry.get('rules') == RULES)
        return {'state': result['state'], 'universe': len(symbols), 'batch': result,
                'advanced': len(advanced), 'retried': retry, **({'retried_extra': extra} if extra else {}),
                'retry_queue': len(retries), 'retry_due': len(due), 'contract_waiting': waiting}


# One batch is two symbols (about 45 s measured 2026-12-31); GitHub starts this workflow about 3
# times a day instead of 12, so one batch a run capped the backfill at ~6 symbols a day while
# FinMind budget was left. A run now repeats batches for up to SECONDS. The inner worker allows
# 60 s a symbol, so a batch starts only with room for two (BATCH_ROOM). The job's other steps
# take about two minutes; the step and job timeouts in defensive-history.yml leave room.
SECONDS = 240
BATCH_ROOM = 2 * refresh_defensive_history.SYMBOL_SECONDS + 10
MAX_BATCHES = 30   # A hard stop on DB use if every batch were instant (cached symbols).
# The inner worker holds the 'annual:worker' lease that Daily's and data-refresh's annual,
# price, EPS and dividend steps also take; they return 'busy' at once and the step still passes.
# While those usually run (Daily 18:20, data-refresh around 19:50, Taipei) only one batch runs.
QUIET = ((17, 50), (20, 30))
_GO_ON = ('finished', 'partial', 'calendar_updated')


def run_many(now=None, seconds=SECONDS, clock=None):
    """Repeat run() until time, budget, a stop state or a batch that did nothing new.

    Selection, retries and persistence stay exactly those of run(); each batch re-reads them.
    Stops: a state other than finished/partial/calendar_updated (busy, idle, universe or
    calendar problems, not_configured), any symbol stopped by a budget, a shared cool-down
    (a cooling symbol in a batch that made no request: going on would only queue more), or
    MAX_BATCHES."""
    import time
    from app.db import budget_used
    clock = clock or time.monotonic
    init_db()   # Once, before the first budget read (run() also calls it; that is cheap).
    deadline = clock() + seconds
    totals, batches, stop = {}, 0, 'time'
    last = None
    def used(day):
        return budget_used('defensive_history:' + str(day))
    while batches < MAX_BATCHES:
        if deadline - clock() < BATCH_ROOM:
            stop = 'time'
            break
        current = now or local_now()
        if batches and QUIET[0] <= (current.hour, current.minute) < QUIET[1]:
            stop = 'quiet_hours'
            break
        day = current.date()
        before = used(day)
        out = run(now)
        batches += 1
        last = out
        after_day = (now or local_now()).date()
        spent = used(day) - before + (used(after_day) if after_day != day else 0)
        totals['requests'] = totals.get('requests', 0) + max(spent, 0)
        symbols = (out.get('batch') or {}).get('symbols') or {}
        for status in symbols.values():
            state = status.get('state', 'unknown')
            totals[state] = totals.get(state, 0) + 1
        if out.get('state') not in _GO_ON:
            stop = out.get('state')
            break
        if out.get('batch', {}).get('state') not in (None, *_GO_ON):
            stop = 'batch_' + str(out['batch'].get('state'))
            break
        if any(status.get('state') == 'budget' for status in symbols.values()):
            stop = 'budget'
            break
        if spent <= 0 and any(status.get('state') == 'cooldown' for status in symbols.values()):
            stop = 'cooldown'
            break
    else:
        stop = 'max_batches'
    summary = {'batches': batches, 'stop': stop, 'counts': totals}
    if last is not None:
        for key in ('universe', 'retry_queue', 'retry_due', 'contract_waiting'):
            if key in last:
                summary[key] = last[key]
    return {**(last or {}), 'state': (last or {}).get('state', 'idle'), 'run': summary}


if __name__ == '__main__':
    print(json.dumps(run_many(), ensure_ascii=False, allow_nan=False))
