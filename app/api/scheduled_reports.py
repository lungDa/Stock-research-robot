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


def _ranking_record(slot, day, outcome, reason):
    return {'source': 'http_scheduler', 'slot': slot, 'date': day, 'mode': 'send',
            'outcome': outcome, 'reason': reason}


def _ranking_result(result, audit):
    # Keep the existing status and scalar counters without copying report
    # bodies, identifiers, or provider fields into the scheduled record.
    from jobs.recommend import RANKING_STATUSES
    status = result.get('status')
    safe = {'status': status if isinstance(status, str) and status in RANKING_STATUSES else 'unknown'}
    for key in ('top10_messages_accepted', 'four_rank_messages_accepted', 'four_build_failed'):
        if key in audit:
            safe[key] = audit[key]
    for key in ('messages_sent', 'four_reports'):
        number = result.get(key)
        if type(number) is int and number >= 0:
            safe[key] = number
    return safe


def execute(slot, day):
    key=f'jobs:scheduled_report:{day}:{slot}'
    started=stamp()
    ranking = slot in ('morning', 'evening')
    audit = {}
    try:
        if str(local_now().date()) != day:
            record = {'state':'expired','finished_at':stamp()}
            if ranking:
                record['ranking_diagnostic'] = _ranking_record(slot, day, 'expired_before_start', 'send_window_expired')
            put(key, record)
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
            result = run_with_diagnostics(slot, source='http_scheduler', dry_run=False,
                                          catch_up=True, diagnostics=audit)
        record = {'state':'attempt_finished','started_at':started,'finished_at':stamp(),
                  'result':_ranking_result(result, audit) if ranking else result}
        if ranking:
            record['ranking_diagnostic'] = audit
        put(key, record)
        log.info("Scheduled LINE job slot=%s result=%s", slot, record['result'])
    except (Exception, SystemExit) as exc:
        try:
            record = {'state':'failed','started_at':started,'finished_at':stamp(),'error_type':type(exc).__name__}
            if ranking:
                record['ranking_diagnostic'] = audit or _ranking_record(
                    slot, day, 'failed', 'scheduler_preflight_failed')
            put(key, record)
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
