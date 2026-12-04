"""Independent HTTP scheduler entry point; GitHub remains the fallback."""
import hmac
import logging
import os
import threading
from datetime import date, datetime, timezone
from app.db import claim, get_many, put
from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Response
from app.services.freshness import local_now
from app.services.ranking_diagnostics import (
    RANKING_ACCEPTANCE_PREFIX, RANKING_COUNT_FIELDS, RANKING_RECORDED_OUTCOMES, RANKING_RECORDED_REASONS,
)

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


def _acceptance_key(slot, day):
    return f'{RANKING_ACCEPTANCE_PREFIX}{day}:{slot}'


def _retain_top10_acceptance(audit, slot, day, finished_at):
    count = audit.get('top10_messages_accepted')
    if (audit.get('outcome') != 'top10_api_accepted' or audit.get('date') != day
            or audit.get('slot') != slot or audit.get('source') != 'http_scheduler'
            or audit.get('mode') != 'send' or type(count) is not int or count <= 0):
        return
    # An immutable one-per-slot/day marker survives subsequent retries and
    # scheduler restarts without combining counts from separate attempts.
    claim(_acceptance_key(slot, day), {
        'source': 'http_scheduler', 'date': day, 'slot': slot,
        'recorded_at': finished_at, 'at': datetime.fromisoformat(finished_at).timestamp(),
        'messages_in_attempt': count,
    })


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
            _retain_top10_acceptance(audit, slot, day, record['finished_at'])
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

def _authorize_scheduler(authorization):
    secret = os.getenv("REPORT_SCHEDULER_TOKEN", "")
    if len(secret) < 32:
        raise HTTPException(503, "Scheduler not configured")
    if not hmac.compare_digest(authorization.encode(), ("Bearer " + secret).encode()):
        raise HTTPException(401, "Unauthorized")


@router.post("/internal/scheduled-reports/{slot}", status_code=202)
def trigger(slot: str, tasks: BackgroundTasks, authorization: str = Header(default="")):
    _authorize_scheduler(authorization)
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



_RANKING_JOB_STATES = frozenset({'queued', 'running', 'expired', 'failed', 'attempt_finished'})
_NO_STORE = {'Cache-Control': 'no-store'}


def _public_timestamp(raw):
    if not isinstance(raw, str) or len(raw) > 40:
        return None
    try:
        ts = datetime.fromisoformat(raw)
        if ts.utcoffset() is not None:
            return ts.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        pass
    return None


def _public_acceptance(record, slot, day):
    if (not isinstance(record, dict) or record.get('source') != 'http_scheduler'
            or record.get('date') != day or record.get('slot') != slot):
        return None
    count = record.get('messages_in_attempt')
    at = _public_timestamp(record.get('recorded_at'))
    if type(count) is int and count > 0 and at is not None:
        return {'recorded_at': at, 'messages_in_attempt': count}
    return None


def _public_job_status(record, slot, day):
    view = {'slot': slot, 'date': day, 'state': 'unknown'}
    if not isinstance(record, dict):
        return view
    state = record.get('state')
    if isinstance(state, str) and state in _RANKING_JOB_STATES:
        view['state'] = state
    for name in ('queued_at', 'started_at', 'finished_at'):
        value = _public_timestamp(record.get(name))
        if value is not None:
            view[name] = value

    diag = record.get('ranking_diagnostic')
    if (not isinstance(diag, dict) or diag.get('slot') != slot or diag.get('date') != day
            or diag.get('source') != 'http_scheduler' or diag.get('mode') != 'send'):
        return view
    outcome = diag.get('outcome')
    if not isinstance(outcome, str) or outcome not in RANKING_RECORDED_OUTCOMES:
        return view
    view['outcome'] = outcome
    reason = diag.get('reason')
    if isinstance(reason, str) and reason in RANKING_RECORDED_REASONS:
        view['reason'] = reason
    for name in RANKING_COUNT_FIELDS:
        number = diag.get(name)
        if type(number) is int and number >= 0:
            view[name] = number
    return view


@router.get("/internal/scheduled-reports/{slot}/status", include_in_schema=False)
def ranking_status(slot: str, response: Response, day: str | None = None,
                   authorization: str = Header(default="")):
    _authorize_scheduler(authorization)
    if slot not in ('morning', 'evening'):
        raise HTTPException(404, "Unknown ranking slot", headers=_NO_STORE)
    if day is None:
        day = local_now().date().isoformat()
    else:
        try:
            if len(day) != 10 or date.fromisoformat(day).isoformat() != day:
                raise ValueError("noncanonical date")
        except ValueError:
            raise HTTPException(400, "Expected day in YYYY-MM-DD", headers=_NO_STORE) from None
    key = f'jobs:scheduled_report:{day}:{slot}'
    acceptance_key = _acceptance_key(slot, day)
    try:
        records = get_many((key, acceptance_key))
    except Exception:
        raise HTTPException(503, "Scheduler storage unavailable", headers=_NO_STORE) from None
    response.headers.update(_NO_STORE)
    view = (_public_job_status(records[key], slot, day) if key in records
            else {'slot': slot, 'date': day, 'state': 'not_recorded'})
    acceptance = _public_acceptance(records.get(acceptance_key), slot, day)
    if acceptance is not None:
        view['first_top10_acceptance'] = acceptance
    return view
