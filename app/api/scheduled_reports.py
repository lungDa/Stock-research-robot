"""Independent HTTP scheduler entry point; GitHub remains the fallback."""
import hmac
import logging
import os
import threading
from datetime import datetime, timezone
from app.db import put
from fastapi import APIRouter, BackgroundTasks, Header, HTTPException
from app.services.freshness import local_now

router = APIRouter()
log = logging.getLogger(__name__)
_gate = threading.Lock()
DUE = {"morning": (11, 30), "watch": (18, 17), "prepare": (18, 40), "evening": (19, 30)}

def stamp():
    return datetime.now(timezone.utc).isoformat()


def execute(slot, day):
    key=f'jobs:scheduled_report:{day}:{slot}'
    started=stamp()
    try:
        if str(local_now().date()) != day:
            put(key, {'state':'expired','finished_at':stamp()})
            return
        put(key, {'state':'running','started_at':started})
        from jobs.maintenance_guard import assert_writable
        assert_writable()
        if slot == "prepare":
            from jobs.recommend import ranking_snapshots, is_session
            today=local_now().date()
            if is_session(today):
                result={'status':'prepared','markets':{m:sum(1 for k,v in rows.items() if k!='_meta' and v.get('date')==day) for m,rows in ranking_snapshots(today).items()}}
            else:
                result={'status':'closed'}
        elif slot == "watch":
            from jobs.watch_digest import run
            result = run()
        else:
            from jobs.recommend import run_with_diagnostics
            result = run_with_diagnostics(slot, source='http_scheduler', dry_run=False, catch_up=True)
        put(key, {'state':'attempt_finished','started_at':started,'finished_at':stamp(),'result':result})
        log.info("Scheduled LINE job slot=%s result=%s", slot, result)
    except (Exception, SystemExit) as exc:
        try:
            put(key, {'state':'failed','started_at':started,'finished_at':stamp(),'error_type':type(exc).__name__})
        except Exception:
            pass
        log.warning("Scheduled LINE job slot=%s failed=%s", slot, type(exc).__name__)
    finally:
        _gate.release()

@router.post("/internal/scheduled-reports/{slot}", status_code=202)
def trigger(slot: str, tasks: BackgroundTasks, authorization: str = Header(default="")):
    secret = os.getenv("REPORT_SCHEDULER_TOKEN", "")
    if len(secret) < 32:
        raise HTTPException(503, "Scheduler not configured")
    if not hmac.compare_digest(authorization.encode(), ("Bearer " + secret).encode()):
        raise HTTPException(401, "Unauthorized")
    if slot not in DUE:
        raise HTTPException(404, "Unknown slot")
    now = local_now()
    if now.weekday() >= 5 or (now.hour, now.minute) < DUE[slot]:
        return {"status": "outside_send_window", "slot": slot}
    if not _gate.acquire(blocking=False):
        return {"status": "busy", "slot": slot}
    day=str(now.date())
    try:
        put(f'jobs:scheduled_report:{day}:{slot}', {'state':'queued','queued_at':stamp()})
        tasks.add_task(execute, slot, day)
    except Exception:
        _gate.release()
        raise HTTPException(503, 'Scheduler storage unavailable')
    return {"status": "queued", "slot": slot}
