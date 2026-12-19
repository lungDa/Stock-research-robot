from contextlib import contextmanager
from datetime import datetime
import json
import threading

import pytest
from requests import HTTPError

from app.api import scheduled_reports
from app.services import ranking_diagnostics
from app.services.freshness import TAIPEI
from jobs import recommend


NOW = datetime(2026, 11, 25, 19, 31, tzinfo=TAIPEI)


def _events(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"')]


def test_cli_reports_evening_failure_and_still_checks_morning(monkeypatch, capsys):
    monkeypatch.setattr(recommend, "local_now", lambda: NOW)
    def fake(slot, **kwargs):
        assert kwargs["catch_up"] and not kwargs["dry_run"]
        if slot == "evening":
            raise recommend.RankingBlocked("target_quotes_missing", "sensitive details")
        return {"status": "already_sent"}

    monkeypatch.setattr(recommend, "run", fake)
    assert recommend.main(["--slot", "auto", "--send"]) == 1
    events = _events(capsys)
    assert [(e["slot"], e["outcome"]) for e in events] == [("evening", "failed"), ("morning", "already_sent")]
    assert events[0] == {"event": "ranking_delivery_attempt", "date": "2026-11-25", "source": "github",
                         "slot": "evening", "mode": "send", "outcome": "failed", "reason": "target_quotes_missing"}
    assert "sensitive" not in json.dumps(events)


def test_http_scheduler_uses_same_diagnostics_without_line(monkeypatch, capsys):
    from jobs import maintenance_guard
    monkeypatch.setattr(maintenance_guard, "assert_writable", lambda: None)
    monkeypatch.setattr(scheduled_reports, "_gate", threading.Lock())
    monkeypatch.setattr(scheduled_reports, "local_now", lambda: NOW)
    monkeypatch.setattr(recommend, "local_now", lambda: NOW)
    state = {}
    monkeypatch.setattr(scheduled_reports, "put", lambda k, v: state.update({k: v}))
    monkeypatch.setattr(recommend, "run", lambda *a, **k: {"status": "no_subscribers"})
    assert scheduled_reports._gate.acquire()
    scheduled_reports.execute("evening", "2026-11-25")
    events = _events(capsys)
    assert len(events) == 1 and events[0]["source"] == "http_scheduler"
    assert events[0]["outcome"] == "no_subscribers"
    assert state["jobs:scheduled_report:2026-11-25:evening"]["state"] == "attempt_finished"
    assert not scheduled_reports._gate.locked()


@pytest.mark.parametrize("top10,four,expected", [
    (0, 0, "no_top10_message_accepted"),
    (0, 1, "no_top10_message_accepted"),
    (2, 1, "top10_api_accepted"),
])
def test_counts_cannot_confuse_other_report_with_top10(monkeypatch, capsys, top10, four, expected):
    result = recommend._delivery_result(False, [{"private": "U123"}], 1, 100, 100-four, 100-four-top10)
    monkeypatch.setattr(recommend, "run", lambda *a, **k: result)
    assert recommend.run_with_diagnostics("evening", source="github", dry_run=False, now=NOW) is result
    event, = _events(capsys)
    assert event["outcome"] == expected
    assert event["top10_messages_accepted"] == top10 and event["four_rank_messages_accepted"] == four
    assert "U123" not in json.dumps(event)


def test_quota_diagnostics_use_worker_result_without_external_calls(monkeypatch, capsys):
    monkeypatch.setattr(recommend, "init_db", lambda: None)
    monkeypatch.setattr(recommend, "is_session", lambda day: True)
    monkeypatch.setattr(recommend, "member_users", lambda: ["private-user"])
    monkeypatch.setattr(recommend, "can_use_personal", lambda user: True)
    monkeypatch.setattr(recommend, "preferences", lambda user: {"enabled": True})
    monkeypatch.setattr(recommend, "get", lambda *a, **k: None)
    monkeypatch.setattr(recommend, "target_day", lambda day, slot: day)

    @contextmanager
    def lease(*args, **kwargs):
        yield True
    monkeypatch.setattr(recommend, "leased", lease)
    def reject():
        raise HTTPError("private token in error body")

    monkeypatch.setattr(recommend, "quota", reject)
    with pytest.raises(recommend.RankingBlocked, match="LINE request") as error:
        recommend.run_with_diagnostics("evening", source="http_scheduler", dry_run=False, now=NOW)
    event, = _events(capsys)
    assert error.value.reason == event["reason"] == "line_quota_unavailable"
    assert "private" not in json.dumps(event)


def test_quota_insufficient_retains_outbox_safety(monkeypatch):
    monkeypatch.setattr(recommend, "get", lambda k: None)
    monkeypatch.setattr(recommend, "put", lambda *a: pytest.fail("must not create outbox"))
    monkeypatch.setattr(recommend, "push", lambda *a: pytest.fail("must not push"))
    with pytest.raises(recommend.RankingBlocked) as exc:
        recommend.deliver("private", "test", ["one"], False, 5)
    assert exc.value.reason == "line_quota_insufficient"


def test_real_worker_four_only_not_counted_as_top10(monkeypatch, capsys):
    monkeypatch.setattr(recommend, "local_now", lambda: NOW)
    from app.day_trader import reporting
    store = {}
    monkeypatch.setattr(recommend, "init_db", lambda: None)
    monkeypatch.setattr(recommend, "is_session", lambda day: True)
    monkeypatch.setattr(recommend, "member_users", lambda: ["private-user"])
    monkeypatch.setattr(recommend, "can_use_personal", lambda user: True)
    monkeypatch.setattr(recommend, "preferences", lambda user: {"enabled": False})
    monkeypatch.setattr(recommend, "get", store.get)
    monkeypatch.setattr(recommend, "put", store.__setitem__)
    monkeypatch.setattr(recommend, "quota", lambda: 100)
    monkeypatch.setattr(recommend, "target_day", lambda day, slot: day)
    monkeypatch.setattr(reporting, "preferences", lambda user: {"enabled": True})
    monkeypatch.setattr(reporting, "refresh_cached", lambda *args, **kwargs: {"rankings": {"one": ["fixture"]}})
    monkeypatch.setattr(reporting, "summary", lambda payload: "fixture message")
    monkeypatch.setattr(recommend, "push", lambda *args: {"delivery_status": "api_accepted_only"})
    # refresh_cached is faked above; never download the TWSE/TPEx snapshots.
    monkeypatch.setattr(recommend, "ranking_snapshots", lambda target: {})

    @contextmanager
    def lease(*args, **kwargs):
        yield True
    monkeypatch.setattr(recommend, "leased", lease)
    report = recommend.run_with_diagnostics("evening", source="http_scheduler", dry_run=False, now=NOW)
    event, = _events(capsys)
    assert report["messages_sent"] == 1
    assert event["four_rank_messages_accepted"] == 1
    assert event["top10_messages_accepted"] == 0
    assert event["outcome"] == "no_top10_message_accepted"
    assert "fixture message" not in json.dumps(event)


@pytest.fixture
def scheduler_records(monkeypatch):
    from jobs import maintenance_guard
    bag = {}
    monkeypatch.setattr(maintenance_guard, "assert_writable", lambda: None)
    monkeypatch.setattr(scheduled_reports, "_gate", threading.Lock())
    monkeypatch.setattr(scheduled_reports, "local_now", lambda: NOW)
    monkeypatch.setattr(recommend, "local_now", lambda: NOW)
    monkeypatch.setattr(scheduled_reports, "put", bag.__setitem__)
    monkeypatch.setattr(ranking_diagnostics, "claim", bag.setdefault)
    assert scheduled_reports._gate.acquire()
    return bag


def test_scheduler_saves_sanitized_partial_outcome(monkeypatch, scheduler_records, caplog):
    monkeypatch.setattr(recommend, "run", lambda *a, **kw: {
        "status": "partial", "messages_sent": 2, "top10_messages_accepted": 2,
        "four_rank_messages_accepted": 0, "four_build_failed": 1,
        "reports": [{"body": "private-body", "user": "private-user"}],
        "token": "private-token",
    })
    with caplog.at_level("INFO"):
        scheduled_reports.execute("evening", "2026-11-25")
    row = scheduler_records["jobs:scheduled_report:2026-11-25:evening"]
    assert row["state"] == "attempt_finished" and row["result"]["status"] == "partial"
    audit = row["ranking_diagnostic"]
    assert audit["outcome"] == "top10_api_accepted" and audit["top10_messages_accepted"] == 2
    assert audit["four_build_failed"] == 1
    assert "private-" not in json.dumps(row) and "private-" not in caplog.text
    assert not scheduled_reports._gate.locked()


@pytest.mark.parametrize("reason,expected", [
    ("send_window_expired", "send_window_expired"),
    ("line_quota_insufficient", "line_quota_insufficient"),
    ("line_push_transport_uncertain", "line_push_transport_uncertain"),
    ("arbitrary-private-reason", "unexpected_failure"),
])
def test_scheduler_persists_only_allowlisted_failure_reason(monkeypatch, scheduler_records, reason, expected):
    def fail(*a, **kw):
        raise recommend.RankingBlocked(reason, "private-details")

    monkeypatch.setattr(recommend, "run", fail)
    scheduled_reports.execute("evening", "2026-11-25")
    row = scheduler_records["jobs:scheduled_report:2026-11-25:evening"]
    assert row["state"] == "failed" and row["ranking_diagnostic"]["reason"] == expected
    assert "private" not in json.dumps(row)
    assert not scheduled_reports._gate.locked()


def test_expired_queued_ranking_records_reason_without_starting_worker(monkeypatch, scheduler_records):
    monkeypatch.setattr(recommend, "run", lambda *a, **kw: pytest.fail("expired task must not run"))
    scheduled_reports.execute("evening", "2026-11-24")
    row = scheduler_records["jobs:scheduled_report:2026-11-24:evening"]
    assert row["state"] == "expired"
    assert row["ranking_diagnostic"]["outcome"] == "expired_before_start"
    assert row["ranking_diagnostic"]["reason"] == "send_window_expired"


def test_guard_failure_leaves_scheduler_preflight_reason(monkeypatch, scheduler_records):
    from jobs import maintenance_guard

    def guard():
        raise SystemExit("private-details")

    monkeypatch.setattr(maintenance_guard, "assert_writable", guard)
    monkeypatch.setattr(recommend, "run", lambda *a, **kw: pytest.fail("guard must prevent ranking"))
    scheduled_reports.execute("morning", "2026-11-25")
    row = scheduler_records["jobs:scheduled_report:2026-11-25:morning"]
    assert row["state"] == "failed"
    assert row["ranking_diagnostic"]["reason"] == "scheduler_preflight_failed"
    assert "private" not in json.dumps(row)
