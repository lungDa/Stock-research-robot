from app import db
from app.db import init_db, put
from jobs import db_latency as dl


def test_measure_reports_milliseconds_only_and_writes_nothing():
    init_db()
    put('universe:scope', {'count': 1, 'secret': 'x'})
    ticks = iter(range(0, 10000))
    out = dl.measure(db.engine, db.get, db.get_many, clock=lambda: next(ticks) / 1000)
    assert set(out) == {'cold_connect_ms', 'round_trip_ms', 'select_on_open_connection_ms', 'app_get_ms',
                        'app_get_many_10_ms', 'pre_ping', 'app_get_per_round_trip'}
    assert all(isinstance(v, (int, float, bool)) or v is None for v in out.values())
    assert 'secret' not in str(out)


def test_main_reports_only_the_error_type(monkeypatch, capsys):
    monkeypatch.setattr(db.engine.dialect, 'name', 'postgresql')
    def boom(*a, **k):
        raise RuntimeError('could not connect to db.secret-host.example')
    monkeypatch.setattr(dl, 'measure', boom)
    dl.main()
    out = capsys.readouterr().out
    assert out.strip() == 'DB_LATENCY {"error": "RuntimeError", "state": "failed"}'


def test_measure_issues_reads_only():
    from sqlalchemy import event
    init_db()
    put('universe:scope', {'count': 1})
    seen = []
    listener = lambda conn, cursor, statement, *a: seen.append(statement.split()[0].upper())
    event.listen(db.engine, 'before_cursor_execute', listener)
    try:
        dl.measure(db.engine, db.get, db.get_many, rounds=1)
    finally:
        event.remove(db.engine, 'before_cursor_execute', listener)
    assert seen and set(seen) <= {'SELECT'}
