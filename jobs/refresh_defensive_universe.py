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
        due = sorted((entry.get('tried', 0), symbol) for symbol, entry in retries.items()
                     if stamp - entry.get('tried', 0) >= RETRY_EVERY)
        retry = due[0][1] if due else None
        fresh = [symbol for symbol in symbols if symbol > last and symbol != retry]
        if not fresh:
            fresh = [symbol for symbol in symbols if symbol != retry]
        # New symbol first, unless the last run starved one side with a budget stop (which ends
        # the call there): then that side goes first. A run with no budget left at all keeps the
        # order, so neither side can be starved for good.
        retry_first = bool(retry and stored.get('first') == 'retry')
        batch = ([retry] if retry_first else []) + fresh[:1 if retry else 2] + ([retry] if retry and not retry_first else [])
        result = refresh_defensive_history.run(batch)
        statuses = result.get('symbols', {})
        advanced = []
        for symbol in (s for s in batch if s != retry):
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
            elif status in ('failed', 'cooldown') or (symbol == retry and status not in (None, 'budget')):
                # A new symbol passed by while failing or cooling (a shared FinMind cool-down can
                # pass many), or a retry that did some work without finishing ('backfilling'):
                # look again in RETRY_EVERY. A budget stop leaves the retry due at once.
                first = (retries.get(symbol) or {}).get('since', stamp)
                retries[symbol] = {'since': first, 'tried': stamp}
                changed = True
        first = stored.get('first', 'fresh')
        def starved(symbol):   # No turn at all: never reached, or stopped before any request.
            status = statuses.get(symbol, {})
            return status.get('state') in (None, 'budget') and not status.get('requests')
        if retry and not starved(batch[0]):
            # The side that went first got its turn: the other side goes first next time only
            # if it was starved; otherwise back to the usual order (new symbol first).
            first = ('fresh' if retry_first else 'retry') if starved(batch[-1]) else 'fresh'
        if first != stored.get('first', 'fresh'):
            changed = True
        if changed:
            put(RETRY, {'symbols': retries, 'checked_at': now.isoformat(),
                        **({'first': first} if first != 'fresh' else {})})
        return {'state': result['state'], 'universe': len(symbols), 'batch': result,
                'advanced': len(advanced), 'retried': retry, 'retry_queue': len(retries)}


if __name__ == '__main__':
    print(json.dumps(run(), ensure_ascii=False, allow_nan=False))
