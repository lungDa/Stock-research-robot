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
    # One hard timeout is a slow source; two in a row is a hang that needs a fix.
    assert step_health({"state": "timeout", "timeout_seconds": 65}) == "degraded"
    assert step_health({"state": "timeout"}, {"state": "finished"}) == "degraded"
    assert step_health({"state": "timeout"}, {"state": "timeout"}) == "broken"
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


def test_worker_failed_state_with_transient_code_is_degraded():
    # Actual result shapes of jobs.refresh_tpex_eps / refresh_eps / refresh_cash_dividends.
    tpex = {"state": "partial", "result": {"state": "failed", "year": 2025, "error_code": "timeout",
            "stage": "x", "reason": "x"}}
    eps = {"state": "partial", "result": {"state": "failed", "eps_requests": 1, "symbol": "2330.TW",
           "error_code": "connection"}}
    cash = {"state": "partial", "result": {"state": "failed", "failed_feeds": 1, "error_code": "http_503"}}
    assert {step_health(x) for x in (tpex, eps, cash)} == {"degraded"}


def test_failure_without_cause_is_broken():
    old_eps = {"state": "partial", "result": {"state": "failed", "eps_requests": 1, "symbol": "2330.TW"}}
    annual = {"state": "partial", "result": {"state": "partial", "failed_feeds": 2, "failure_details": []}}
    assert step_health(old_eps) == "broken"
    assert step_health(annual) == "broken"


def test_annual_result_shapes():
    quota = {"state": "partial", "result": {"state": "partial", "failed_feeds": 1,
             "failure_details": [{"error_code": "http_402"}]}}
    parser = {"state": "partial", "result": {"state": "partial", "failed_feeds": 1,
              "failure_details": [{"error_code": "contract"}]}}
    idle = {"state": "partial", "result": {"state": "partial", "failed_feeds": 0, "annual_requests": 0,
            "failure_details": [], "reason": "feed_cooldown", "skipped_feed_cooldown": 40, "total_tasks": 40}}
    assert step_health(quota) == "degraded"
    assert step_health(parser) == "broken"
    assert step_health(idle) == "ok"


def test_daily_scan_job_budget_covers_backfill_ceilings():
    text = Path(".github/workflows/daily.yml").read_text(encoding="utf-8")
    scan = text.split("\n  notify:")[0]
    job = int(re.search(r"\n    timeout-minutes: (\d+)", scan).group(1))
    steps = sum(int(x) for x in re.findall(r"\n        timeout-minutes: (\d+)", scan))
    assert job >= steps + 2, (job, steps)


def test_cooldown_is_ok_only_when_every_task_was_cooling():
    stopped_early = {"state": "partial", "result": {"state": "partial", "failed_feeds": 0, "annual_requests": 0,
                     "failure_details": [], "reason": "feed_cooldown", "skipped_feed_cooldown": 3,
                     "skipped_budget": 5, "total_tasks": 40}}
    assert step_health(stopped_early) == "degraded"


def test_one_transient_code_cannot_hide_an_uncoded_failed_feed():
    mixed = {"state": "partial", "result": [
        {"market": "TWO", "status": "1筆；完整=False", "failure": {"error_code": "budget"}},
        {"market": "TW", "status": "failed:ValueError"}]}
    assert step_health(mixed) == "broken"


def test_finmind_workers_report_codes(monkeypatch):
    """tw_prices / us_prices / corporate_actions must explain each failed feed."""
    import requests
    from app.providers.finmind_batch import SourceRejected
    from app.providers.source_errors import describe
    assert describe(SourceRejected(402), "x")["error_code"] == "http_402"
    assert describe(requests.Timeout(), "x")["error_code"] == "timeout"
    for path in ("jobs/refresh_tw_prices.py", "jobs/refresh_us_prices.py", "jobs/refresh_corporate_actions.py"):
        assert "'failure_details':failure_details" in Path(path).read_text(encoding="utf-8"), path


def test_annual_valid_empty_response_is_degraded_not_broken():
    from jobs.refresh_annual import NO_DATA_ERRORS
    from app.providers import finmind_batch
    source = Path(finmind_batch.__file__).read_text(encoding="utf-8")
    assert all(message in source or message in Path("jobs/refresh_annual.py").read_text(encoding="utf-8")
               for message in NO_DATA_ERRORS)
    empty = {"state": "partial", "result": {"state": "partial", "failed_feeds": 1,
             "failure_details": [{"error_code": "no_data"}]}}
    assert step_health(empty) == "degraded"


def test_consecutive_timeout_survives_an_interrupted_run(monkeypatch):
    import subprocess
    from app.db import get, put
    from jobs import refresh_data
    monkeypatch.setattr(refresh_data, "STEPS", ["annual"])
    def hang(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 1)
    monkeypatch.setattr(refresh_data.subprocess, "run", hang)
    first = refresh_data.run()
    assert first["step_health"]["annual"] == "degraded"
    # A later run that was killed before reaching this step overwrote the run document.
    put("jobs:data_refresh", {"state": "running", "steps": {}})
    second = refresh_data.run()
    assert second["step_health"]["annual"] == "broken"
    assert get("jobs:data_refresh:last_steps")["annual"]["state"] == "timeout"
