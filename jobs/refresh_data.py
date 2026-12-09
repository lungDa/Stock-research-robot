"""Bounded, resumable data refresh. Each feed runs in a separate process."""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from app.db import init_db, put, leased

STEPS = [
    "maintenance", "market_metadata", "universe", "tw_prices", "history", "corporate_actions", "fundamentals",
    "cash_dividends", "tw_financials", "eps_first", "eps_second", "tpex_eps",
    "coverage_diagnostic", "annual", "us_prices", "paid",
]
STEP_TIMEOUT = max(15, int(os.getenv("REFRESH_STEP_TIMEOUT_SECONDS", "65")))


# Source-side conditions that keep existing data and retry on a later run.
# They are reported as warnings, not as a failed workflow, so a red run means
# something needs a code or configuration change.
DEGRADED_STATES = {"partial", "limited", "cooldown", "busy"}
TRANSIENT_CODES = {"timeout", "connection", "budget", "http_403", "http_408", "http_429"}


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


def step_health(entry):
    """Return ok, degraded (source temporarily unavailable) or broken."""
    state = entry.get("state")
    if state == "finished":
        return "ok"
    if state != "partial":
        return "broken"  # failed, timeout, missing structured result
    value = entry.get("result")
    if value is None:
        return "broken"
    if (isinstance(value, dict) and value.get("stop_reason") == "feed_cooldown"
            and not value.get("failed_feeds") and not value.get("failures")):
        return "ok"  # every task succeeded recently and is waiting for its next window
    for code in _error_codes(value):
        if not (code in TRANSIENT_CODES or (code.startswith("http_5") and len(code) == 8)):
            return "broken"  # contract/json/unknown: the source format needs attention
    if isinstance(value, dict) and value.get("state") not in DEGRADED_STATES | {"finished", None}:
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
        result = {"state": "running", "started_at": utcnow(), "steps": {}}
        put("jobs:data_refresh", result)
        for name in STEPS:
            print(f"START {name}", flush=True)
            try:
                proc = subprocess.run(
                    [sys.executable, "-m", "jobs.refresh_step", name],
                    capture_output=True, text=True, timeout=(90 if name == 'cash_dividends' else STEP_TIMEOUT),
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
                            
                        ):
                            state = "partial"
                        if name == "fundamentals" and isinstance(value, list) and any(
                            isinstance(row, dict) and str(row.get("status", "")).startswith("failed:") for row in value
                        ):
                            state = "partial"
                        entry = {"state": state, "result": value}
                    except (ValueError, IndexError):
                        entry = {"state": "failed", "reason": "missing structured result"}
            except subprocess.TimeoutExpired:
                entry = {"state": "timeout", "timeout_seconds": (90 if name == 'cash_dividends' else STEP_TIMEOUT)}
                print(f"TIMEOUT {name} after {entry['timeout_seconds']}s", flush=True)
            except Exception as exc:
                entry = {"state": "failed", "reason": type(exc).__name__}
                print(f"FAILED {name}: {type(exc).__name__}", flush=True)
            result["steps"][name] = entry
            if name == 'tw_financials':
                try:
                    from jobs.tw_financial_summary import write_summary
                    write_summary(entry)
                except Exception as exc:
                    print(f"WARNING: financial summary unavailable: {type(exc).__name__}", flush=True)
            result["updated_at"] = utcnow()
            put("jobs:data_refresh", result)
            print(f"END {name}: {entry['state']} ({len(result['steps'])}/{len(STEPS)})", flush=True)
        result["state"] = ("finished" if all(x["state"] == "finished" for x in result["steps"].values()) else "partial")
        health = {name: step_health(entry) for name, entry in result["steps"].items()}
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

