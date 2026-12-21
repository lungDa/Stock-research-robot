"""Behavior of the real scheduling entry points when some LINE pushes fail."""
from datetime import datetime
import json
from threading import Lock

from fastapi.testclient import TestClient
import pytest
from requests import Timeout

from app.api import scheduled_reports as api
from app.api.server import app
from app.day_trader import reporting
from app.db import get, put
from app.services.freshness import TAIPEI
from app.services.ranking_diagnostics import acceptance_key
from jobs import recommend


NOW = datetime(2026, 12, 4, 19, 32, tzinfo=TAIPEI)
DAY = NOW.date().isoformat()
MARKER = acceptance_key("evening", DAY)
TOP = f"recommendations:outbox:{DAY}:evening:fixture"
FOUR = f"four_rankings:outbox:{DAY}:evening:fixture"
STATUS = "/internal/scheduled-reports/evening/status"
TOKEN = "s" * 40


@pytest.fixture
def worker(monkeypatch):
    monkeypatch.setenv("REPORT_STATUS_TOKEN", TOKEN)
    monkeypatch.delenv("REPORT_SCHEDULER_TOKEN", raising=False)
    monkeypatch.setattr(api, "_gate", Lock())
    monkeypatch.setattr(api, "local_now", lambda: NOW)
    monkeypatch.setattr(recommend, "local_now", lambda: NOW)
    monkeypatch.setattr(recommend, "member_users", lambda: ["fixture"])
    monkeypatch.setattr(recommend, "can_use_personal", lambda *a: True)
    monkeypatch.setattr(recommend, "preferences", lambda *a: {"enabled": True})
    monkeypatch.setattr(reporting, "preferences", lambda *a: {"enabled": False})
    monkeypatch.setattr(recommend, "is_session", lambda *a: True)
    monkeypatch.setattr(recommend, "target_day", lambda day, slot: day)
    monkeypatch.setattr(recommend, "quota", lambda: 100)
    monkeypatch.setattr(recommend, "push", lambda *a: pytest.fail("real LINE disabled"))
    monkeypatch.setattr(recommend, "push_message", lambda *a: pytest.fail("real LINE disabled"))
    return TestClient(app, headers={"Authorization": "Bearer " + TOKEN})


def seed(key, messages):
    put(key, {"created_at": recommend.time.time(), "messages": [
        {"text": f"private-body-{i}", "sent": sent, "retry_key": f"fixture-retry-{i}"}
        for i, sent in enumerate(messages)
    ]})


def accepted():
    return {"delivery_status": "api_accepted_only", "http_status": 200, "request_id": "private-id"}


def event(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"')][-1]


def http_run():
    assert api._gate.acquire(blocking=False)
    api.execute("evening", DAY)


@pytest.mark.parametrize("source", ["github", "http_scheduler"])
def test_first_new_acceptance_survives_later_timeout_and_retry(source, worker, monkeypatch, capsys):
    seed(TOP, [True, False, False])
    calls = []

    def send(user, text, key):
        calls.append(key)
        if len(calls) == 2:
            raise Timeout("private-transport")
        return accepted()

    monkeypatch.setattr(recommend, "push", send)
    if source == "github":
        assert recommend.main(["--slot", "evening", "--send"]) == 1
    else:
        http_run()
    audit = event(capsys)
    assert audit["outcome"] == "failed" and audit["reason"] == "line_push_transport_uncertain"
    assert audit["top10_messages_accepted"] == 1 and "private" not in json.dumps(audit)
    view = worker.get(STATUS).json()
    marker = get(MARKER)
    assert view["first_top10_acceptance"] == {
        "source": source, "messages_in_attempt": 1, "recorded_at": marker["recorded_at"],
    }
    assert "private" not in json.dumps(view) and "private" not in json.dumps(marker)
    if source == "http_scheduler":
        assert view["state"] == "failed" and view["top10_messages_accepted"] == 1
    else:
        assert view["state"] == "not_recorded"
    assert [m["sent"] for m in get(TOP)["messages"]] == [True, True, False]
    # Retry the unfinished message only, with the original key; marker stays immutable.
    assert recommend.main(["--slot", "evening", "--send"]) == 0
    assert calls == ["fixture-retry-1", "fixture-retry-2", "fixture-retry-2"]
    assert get(MARKER) == marker and all(m["sent"] for m in get(TOP)["messages"])


def test_four_mode_only_acceptance_followed_by_failed_push_is_not_top10(worker, monkeypatch, capsys):
    seed(FOUR, [False, False])
    monkeypatch.setattr(reporting, "preferences", lambda *a: {"enabled": True})
    # Four-mode only: Top 10 now runs first, so leave it unsubscribed rather than let it
    # build a real report from live market data.
    monkeypatch.setattr(recommend, "preferences", lambda *a: {"enabled": False})

    def send(user, text, key):
        if key.endswith("1"):
            raise Timeout("private-transport")
        return accepted()

    monkeypatch.setattr(recommend, "push", send)
    assert recommend.main(["--slot", "evening", "--send"]) == 1
    assert event(capsys)["outcome"] == "failed"
    assert get(MARKER) is None
    assert "first_top10_acceptance" not in worker.get(STATUS).json()


def test_top10_timeout_without_positive_response_does_not_create_marker(worker, monkeypatch, capsys):
    seed(TOP, [True, False])

    def fail(*a):
        raise Timeout("uncertain")

    monkeypatch.setattr(recommend, "push", fail)
    http_run()
    assert "top10_messages_accepted" not in event(capsys)
    assert get(MARKER) is None
    assert worker.get(STATUS).json()["state"] == "failed"


def test_api_acceptance_survives_failure_to_update_outbox(worker, monkeypatch, capsys):
    seed(TOP, [False])
    monkeypatch.setattr(recommend, "push", lambda *a: accepted())

    def storage_failure(documents, key, owner, seconds=180):
        assert list(documents) == [TOP]
        raise RuntimeError("private storage failure")

    monkeypatch.setattr(recommend, "put_many_leased", storage_failure)
    http_run()
    audit = event(capsys)
    assert audit["outcome"] == "failed" and audit["reason"] == "unexpected_failure"
    assert worker.get(STATUS).json()["first_top10_acceptance"]["messages_in_attempt"] == 1
    assert get(TOP)["messages"][0]["sent"] is False
