"""Where the time goes in one database read from the Actions runner (quality item 36).

The Daily scan measured about 0.8 s per document read (58 reads, 47.9 s). One read through
app.db.get is: pool checkout (pool_pre_ping runs SELECT 1 first), BEGIN, SELECT by key,
ROLLBACK. This probe times each piece a few times and prints one ``DB_LATENCY`` JSON line
(milliseconds, one ratio and the pre-ping flag: no host, no document contents). Read-only: it writes nothing.

Usage: python -m jobs.db_latency
"""
import json
import statistics
import time

ROUNDS = 5
PROBE_KEY = 'universe:scope'   # Small, always present; its contents are never printed.


def _ms(seconds):
    return round(seconds * 1000, 1)


def measure(engine, get, get_many, clock=time.perf_counter, rounds=ROUNDS):
    from sqlalchemy import text
    out = {}
    started = clock()
    # In a fresh process this is a cold connection: TCP + TLS + auth, dialect setup and, if
    # Neon was idle, its wake-up. Later checkouts reuse it (pool_use_lifo).
    raw = engine.raw_connection()
    out['cold_connect_ms'] = _ms(clock() - started)
    raw.close()
    pings, selects, gets, batch = [], [], [], []
    with engine.connect() as conn:
        for _ in range(rounds):
            t = clock(); conn.execute(text('SELECT 1')); pings.append(clock() - t)
            t = clock()
            conn.execute(text('SELECT payload FROM documents WHERE key = :k'), {'k': PROBE_KEY}).fetchall()
            selects.append(clock() - t)
        conn.rollback()
    for _ in range(rounds):
        t = clock(); get(PROBE_KEY); gets.append(clock() - t)
    keys = [PROBE_KEY] + [f'probe:missing:{i}' for i in range(9)]
    for _ in range(rounds):
        t = clock(); get_many(keys); batch.append(clock() - t)
    for name, values in (('round_trip_ms', pings), ('select_on_open_connection_ms', selects),
                         ('app_get_ms', gets), ('app_get_many_10_ms', batch)):
        out[name] = _ms(statistics.median(values))
    out['pre_ping'] = bool(getattr(engine.pool, '_pre_ping', False))
    # app_get divided by one SELECT 1: an estimate of round-trip equivalents, not a count.
    out['app_get_per_round_trip'] = round(out['app_get_ms'] / out['round_trip_ms'], 1) if out['round_trip_ms'] else None
    return out


def main():  # pragma: no cover - entry point
    try:
        from app import db
        if db.engine.dialect.name != 'postgresql':
            result = {'state': 'skipped', 'error': 'not_postgresql'}
        else:
            result = {'state': 'ok', **measure(db.engine, db.get, db.get_many)}
    except Exception as exc:   # The type only: messages can name the host.
        result = {'state': 'failed', 'error': type(exc).__name__}
    print('DB_LATENCY ' + json.dumps(result, sort_keys=True), flush=True)


if __name__ == '__main__':
    main()
