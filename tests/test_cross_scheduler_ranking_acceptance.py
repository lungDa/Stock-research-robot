"""First positive LINE observation across real scheduler entry points and test SQLite."""
from datetime import datetime
from threading import Lock

from fastapi.testclient import TestClient
import pytest

from app.api import scheduled_reports
from app.api.server import app
from app.db import get, documents_with_prefix
from app.services import ranking_diagnostics
from app.services.freshness import TAIPEI
from jobs import recommend


NOW = datetime(2026, 12, 4, 12, 46, 35, tzinfo=TAIPEI)
DAY = NOW.date().isoformat()
TOKEN = "t" * 40
KEY = ranking_diagnostics.acceptance_key("morning", DAY)
PATH = "/internal/scheduled-reports/morning/status"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("REPORT_SCHEDULER_TOKEN", raising=False)
    monkeypatch.setenv("REPORT_STATUS_TOKEN", TOKEN)
    monkeypatch.setattr(recommend, "local_now", lambda: NOW)
    monkeypatch.setattr(scheduled_reports, "local_now", lambda: NOW)
    monkeypatch.setattr(scheduled_reports, "_gate", Lock())
    monkeypatch.setattr(recommend, "push", lambda *a, **k: pytest.fail("No real LINE"))
    monkeypatch.setattr(recommend, "push_message", lambda *a, **k: pytest.fail("No real LINE"))
    return TestClient(app, headers={"Authorization": "Bearer " + TOKEN})


def http_execute():
    assert scheduled_reports._gate.acquire(blocking=False)
    scheduled_reports.execute("morning", DAY)


def test_real_morning_pattern_github_acceptance_then_already_sent(monkeypatch, client):
    attempts = iter([
        {"status": "sent", "top10_messages_accepted": 2, "four_rank_messages_accepted": 1},
        {"status": "already_sent"},
    ])
    monkeypatch.setattr(recommend, "run", lambda *a, **k: next(attempts))
    assert recommend.main(["--slot", "auto", "--send"]) == 0
    marker = get(KEY)
    assert set(marker) == {"date", "slot", "source", "recorded_at", "at", "messages_in_attempt"}
    assert recommend.main(["--slot", "auto", "--send"]) == 0
    assert get(KEY) == marker
    view = client.get(PATH).json()
    assert view["state"] == "not_recorded"
    assert view["first_top10_acceptance"] == {
        "source": "github", "recorded_at": marker["recorded_at"], "messages_in_attempt": 2,
    }
    assert "first_top10_acceptance" not in client.get(PATH, params={"day": "2026-12-03"}).json()
    assert "first_top10_acceptance" not in client.get(PATH.replace("morning", "evening")).json()


@pytest.mark.parametrize("first", ["github", "http_scheduler"])
def test_atomic_first_writer_preserves_partial_evidence_across_sources(first, monkeypatch, client):
    attempts = iter([
        {"status": "partial", "top10_messages_accepted": 1, "four_build_failed": 1},
        {"status": "sent", "top10_messages_accepted": 2},
    ])
    monkeypatch.setattr(recommend, "run", lambda *a, **kw: next(attempts))
    if first == "github":
        # Workflow still marks incomplete four-mode work as failed.
        assert recommend.main(["--slot", "morning", "--send"]) == 1
        http_execute()
    else:
        http_execute()
        assert recommend.main(["--slot", "morning", "--send"]) == 0
    assert len(documents_with_prefix(ranking_diagnostics.RANKING_ACCEPTANCE_PREFIX)) == 1
    view = client.get(PATH).json()
    assert view["first_top10_acceptance"]["messages_in_attempt"] == 1
    assert view["first_top10_acceptance"]["source"] == first
    assert view["top10_messages_accepted"] == (2 if first == "github" else 1)


@pytest.mark.parametrize(("result", "send"), [
    ({"status": "already_sent"}, True),
    ({"status": "sent", "top10_messages_accepted": 0, "four_rank_messages_accepted": 1}, True),
    ({"status": "sent", "top10_messages_accepted": True}, True),
    ({"status": "preview", "top10_messages_accepted": 4}, False),
    ({"status": "sent", "top10_messages_accepted": 4}, False),
])
def test_cli_without_positive_send_evidence_does_not_create_marker(result, send, monkeypatch, client):
    monkeypatch.setattr(recommend, "run", lambda *a, **k: result)
    assert recommend.main(["--slot", "morning"] + (["--send"] if send else [])) == 0
    assert get(KEY) is None
    assert "first_top10_acceptance" not in client.get(PATH).json()


def test_marker_storage_failure_does_not_reclassify_delivery_or_retry(monkeypatch, client, caplog):
    calls = []
    def run(slot, **kwargs):
        calls.append(slot)
        return {"status": "sent", "top10_messages_accepted": 2}

    def fail(*args):
        raise RuntimeError("sensitive storage detail")

    monkeypatch.setattr(recommend, "run", run)
    monkeypatch.setattr(ranking_diagnostics, "claim", fail)
    assert recommend.main(["--slot", "morning", "--send"]) == 0
    http_execute()
    assert calls == ["morning", "morning"]
    view = client.get(PATH).json()
    assert view["state"] == "attempt_finished" and view["outcome"] == "top10_api_accepted"
    assert "first_top10_acceptance" not in view
    assert caplog.text.count("Top 10 acceptance record unavailable") == 2
    assert "sensitive" not in caplog.text
