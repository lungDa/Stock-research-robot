"""Manual PostgreSQL check: a writer that waits for the lease row lock past
its lease expiry must not commit (app.db.put_many_leased).

Usage: DATABASE_URL=postgresql://... python -m scripts.check_lease_commit_race
Uses keys race:L / race:doc only.
"""
import threading, time
from sqlalchemy import text
from app.db import init_db, acquire_lease, put_many_leased, get, engine, Session
init_db()
owner = acquire_lease('race:L', 2)
assert put_many_leased({'race:doc': {'v': 1}}, 'race:L', owner, seconds=2)
print('live owner write ok', get('race:doc'))
def hold():
    with engine.connect() as c:
        t = c.begin()
        c.execute(text("select * from worker_leases where key='race:L' for update"))
        time.sleep(3.5)
        t.commit()
th = threading.Thread(target=hold); th.start(); time.sleep(0.5)
start = time.time()
ok = put_many_leased({'race:doc': {'v': 2}}, 'race:L', owner, seconds=2)
print('after waiting for lock past expiry:', ok, 'waited', round(time.time()-start, 1), 'doc', get('race:doc'))
th.join()
