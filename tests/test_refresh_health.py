"""A red data-refresh run must mean a code/config problem, not a slow source."""
import re
from pathlib import Path
from jobs.refresh_data import step_health


def test_finished_is_ok():
    assert step_health({"state": "finished", "result": {"state": "finished"}}) == "ok"


def test_all_feeds_recently_succeeded_is_ok():
    entry = {"state": "partial", "result": {"state": "cooldown", "stop_reason": "feed_cooldown",
             "failed_feeds": 0, "failures": [], "skipped_feed_cooldown": 18, "total_tasks": 18}}
    assert step_health(entry) == "ok"


def test_source_timeout_and_http_403_are_degraded():
    cash = {"state": "partial", "result": {"state": "partial", "failed_feeds": 10, "updated_fields": 0,
            "failure_details": [{"error_code": "timeout"}]}}
    paid = {"state": "partial", "result": {"state": "partial", "failed_feeds": 1,
            "failures": [{"error_code": "http_403"}]}}
    busy = {"state": "partial", "result": {"state": "busy"}}
    server = {"state": "partial", "result": {"state": "partial", "failures": [{"error_code": "http_503"}]}}
    assert {step_health(x) for x in (cash, paid, busy, server)} == {"degraded"}


def test_contract_failure_and_crash_are_broken():
    fundamentals = {"state": "partial", "result": [
        {"market": "TW", "status": "4筆；完整=True"},
        {"market": "TWO", "status": "failed:ValueError", "failure": {"error_code": "contract"}}]}
    assert step_health(fundamentals) == "broken"
    assert step_health({"state": "failed", "exit_code": 1}) == "broken"
    assert step_health({"state": "timeout", "timeout_seconds": 65}) == "broken"
    assert step_health({"state": "partial", "result": None}) == "broken"
    assert step_health({"state": "partial", "result": {"state": "failed"}}) == "broken"


def test_daily_backfill_steps_cannot_skip_scan_or_digest():
    text = Path(".github/workflows/daily.yml").read_text(encoding="utf-8")
    steps = re.split(r"\n      - ", text.split("\n  notify:")[0])
    for step in steps:
        name = step.splitlines()[0]
        if re.match(r"name: (Refresh|Continue|Backfill)", name):
            assert "continue-on-error: true" in step, name
        if name.startswith("name: Scan"):
            assert "continue-on-error" not in step
