"""Bounded, resumable data refresh. Each feed runs in a separate process."""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from app.db import init_db, get, put, put_many, leased

STEPS = [
    "maintenance", "market_metadata", "universe", "tw_prices", "history", "corporate_actions", "fundamentals",
    "cash_dividends", "tw_financials", "eps_first", "eps_second", "tpex_eps",
    "coverage_diagnostic", "annual", "us_prices", "paid",
]
STEP_TIMEOUT = max(15, int(os.getenv("REFRESH_STEP_TIMEOUT_SECONDS", "65")))
# History holds its lease for SECONDS + REBUILD_EXTRA (+30) and checks the clock itself, so its
# subprocess limit follows those budgets instead of the shared 65 s.
HISTORY_STEP_TIMEOUT = max(STEP_TIMEOUT, int(float(os.getenv("HISTORY_SECONDS", "24"))
                                             + float(os.getenv("HISTORY_REBUILD_EXTRA", "15"))) + 45)
STEP_TIMEOUTS = {"cash_dividends": 90, "history": HISTORY_STEP_TIMEOUT}


# Source-side conditions that keep existing data and retry on a later run.
# They are reported as warnings, not as a failed workflow, so a red run means
# something needs a code or configuration change.
DEGRADED_STATES = {"partial", "limited", "cooldown", "busy"}
# no_data: a valid official/FinMind response without rows for that symbol.
TRANSIENT_CODES = {"timeout", "connection", "budget", "no_data", "http_402", "http_403", "http_408", "http_429"}


def _error_codes(value):
    """Collect error_code values from a step result without trusting its shape."""
    found = []
    def visit(item, depth=0):
        if depth > 4:
            return
        if isinstance(item, dict):
            code = item.get("error_code")
            if isinstance(code, str):
                found.append(code)
            for child in item.values():
                visit(child, depth + 1)
        elif isinstance(item, list):
            for child in item[:50]:
                visit(child, depth + 1)
    visit(value)
    return found


def step_health(entry, previous=None):
    """Return ok, degraded (source temporarily unavailable) or broken.

    previous: the same step's entry from the last run. One hard subprocess
    timeout is usually a slow source and keeps existing data; the same step
    timing out on two consecutive runs is treated as a hang needing a fix.
    """
    state = entry.get("state")
    if state == "finished":
        return "ok"
    if state == "timeout":
        return "broken" if isinstance(previous, dict) and previous.get("state") == "timeout" else "degraded"
    if state != "partial":
        return "broken"  # failed, timeout, missing structured result
    value = entry.get("result")
    if value is None:
        return "broken"
    codes = _error_codes(value)
    for code in codes:
        if not (code in TRANSIENT_CODES or (code.startswith("http_5") and len(code) == 8)):
            return "broken"  # contract/json/unknown: the source format needs attention
    inner = value.get("state") if isinstance(value, dict) else None
    if isinstance(value, list):
        # Every failed feed must carry its own cause; one transient code must
        # not hide a separate failure that has none.
        for row in value:
            if isinstance(row, dict) and str(row.get("status", "")).startswith("failed:") and not _error_codes(row):
                return "broken"
    failed = (inner == "failed" or (isinstance(value, dict) and (value.get("failed_feeds") or value.get("failures"))))
    if failed and not codes:
        return "broken"  # a failure without a recorded cause cannot be shown to be transient
    total = value.get("total_tasks") if isinstance(value, dict) else None
    if (isinstance(value, dict) and not failed
            and "feed_cooldown" in (value.get("stop_reason"), value.get("reason"))
            and isinstance(total, int) and total > 0 and value.get("skipped_feed_cooldown") == total):
        return "ok"  # nothing was due: every task is waiting for its next window
    if isinstance(value, dict) and inner not in DEGRADED_STATES | {"failed", "finished", None}:
        return "broken"
    return "degraded"


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def run():
    init_db()
    # Allow the worker enough time for all bounded steps; a killed worker's
    # lease expires automatically, avoiding permanent lockout.
    with leased("data:scheduled", 1440) as owned:
        if not owned:
            print("Refresh skipped: another worker owns data:scheduled", flush=True)
            return {"state": "busy"}
        # Last outcome per step, kept apart from the run document so an
        # interrupted run cannot erase the previous timeout.
        previous_steps = get("jobs:data_refresh:last_steps", {})
        if not isinstance(previous_steps, dict):
            previous_steps = {}
        last_steps = dict(previous_steps)
        result = {"state": "running", "started_at": utcnow(), "steps": {}}
        put("jobs:data_refresh", result)
        for name in STEPS:
            print(f"START {name}", flush=True)
            try:
                proc = subprocess.run(
                    [sys.executable, "-m", "jobs.refresh_step", name],
                    capture_output=True, text=True, timeout=STEP_TIMEOUTS.get(name, STEP_TIMEOUT),
                    check=False,
                )
                if proc.stdout:
                    print(proc.stdout[-6000:], flush=True)
                if proc.stderr:
                    print(proc.stderr[-3000:], file=sys.stderr, flush=True)
                if proc.returncode:
                    entry = {"state": "failed", "exit_code": proc.returncode}
                else:
                    try:
                        value = json.loads(proc.stdout.strip().splitlines()[-1])
                        state = "partial" if value is None else "finished"
                        if isinstance(value, dict) and (
                            value.get("state") in ("failed", "partial", "busy", "limited", "cooldown")
                            or value.get("failed_feeds", 0)
                            or value.get("failures")
                        ):
                            state = "partial"
                        if name == "fundamentals" and isinstance(value, list) and any(
                            isinstance(row, dict) and (str(row.get("status", "")).startswith("failed:")
                                                       or row.get("failure")) for row in value
                        ):
                            state = "partial"
                        entry = {"state": state, "result": value}
                    except (ValueError, IndexError):
                        entry = {"state": "failed", "reason": "missing structured result"}
            except subprocess.TimeoutExpired:
                entry = {"state": "timeout", "timeout_seconds": STEP_TIMEOUTS.get(name, STEP_TIMEOUT)}
                print(f"TIMEOUT {name} after {entry['timeout_seconds']}s", flush=True)
            except Exception as exc:
                entry = {"state": "failed", "reason": type(exc).__name__}
                print(f"FAILED {name}: {type(exc).__name__}", flush=True)
            result["steps"][name] = entry
            last_steps[name] = {"state": entry["state"], "at": utcnow()}
            if name == 'tw_financials':
                try:
                    from jobs.tw_financial_summary import write_summary
                    write_summary(entry)
                except Exception as exc:
                    print(f"WARNING: financial summary unavailable: {type(exc).__name__}", flush=True)
            result["updated_at"] = utcnow()
            put_many({"jobs:data_refresh": result, "jobs:data_refresh:last_steps": last_steps})
            print(f"END {name}: {entry['state']} ({len(result['steps'])}/{len(STEPS)})", flush=True)
        result["state"] = ("finished" if all(x["state"] == "finished" for x in result["steps"].values()) else "partial")
        health = {name: step_health(entry, previous_steps.get(name)) for name, entry in result["steps"].items()}
        result["health"] = ("broken" if "broken" in health.values() else
                            "degraded" if "degraded" in health.values() else "ok")
        result["step_health"] = health
        result["updated_at"] = utcnow()
        put("jobs:data_refresh", result)
        return result


if __name__ == "__main__":
    outcome = run()
    print(json.dumps(outcome, ensure_ascii=False, default=str), flush=True)
    for name, health in outcome.get("step_health", {}).items():
        if health == "degraded":
            print(f"::warning::Refresh {name}: source temporarily unavailable; kept existing data", flush=True)
        elif health == "broken":
            print(f"::error::Refresh {name}: {outcome['steps'][name]['state']}", flush=True)
    # Fail the run only when a step needs a code or configuration change.
    # "busy" means another worker owns the lease and is not a failure.
    if outcome.get("health") == "broken":
        sys.exit(1)

