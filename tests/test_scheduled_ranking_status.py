from datetime import datetime
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import scheduled_reports as api
from app.services.freshness import TAIPEI

TOKEN = "s" * 40
HEADERS = {"Authorization": "Bearer " + TOKEN}
TODAY = datetime(2026, 11, 25, 19, 35, tzinfo=TAIPEI)
PATH = "/internal/scheduled-reports/evening/status"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("REPORT_SCHEDULER_TOKEN", TOKEN)
    monkeypatch.setattr(api, "local_now", lambda: TODAY)
    monkeypatch.setattr(api, "execute", lambda *a: pytest.fail("GET must not call a worker"))
    monkeypatch.setattr(api, "put", lambda *a: pytest.fail("GET must not write"))
    app = FastAPI()
    app.include_router(api.router)
    return TestClient(app)


def test_auth_and_validation_apply_before_storage_reads(client, monkeypatch):
    monkeypatch.setattr(api, "get", lambda *a: pytest.fail("should not read storage"))
    assert client.get(PATH).status_code == 401
    assert client.get(PATH, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/internal/scheduled-reports/watch/status", headers=HEADERS).status_code == 404
    for malformed in ("", "20261125", "2026-W48-3", "2026-11-31", "../../../"):
        assert client.get(PATH, params={"day": malformed}, headers=HEADERS).status_code == 400
    monkeypatch.delenv("REPORT_SCHEDULER_TOKEN")
    assert client.get(PATH, headers=HEADERS).status_code == 503


def test_success_reads_one_expected_key_without_locks_or_side_effects(client, monkeypatch):
    requested = []
    lock = threading.Lock()
    monkeypatch.setattr(api, "_gate", lock)

    def lookup(key, default):
        requested.append(key)
        return {"state": "failed", "started_at": "2026-11-24T19:31:17+08:00",
                "finished_at": "bad timestamp private",
                "result": {"message": "private-text"},
                "recipient": "private-user", "retry_key": "private-retry",
                "ranking_diagnostic": {"slot": "evening", "date": "2026-11-24",
                    "source": "http_scheduler", "mode": "send", "reason": "line_push_transport_uncertain",
                    "outcome": "failed", "top10_messages_accepted": 0, "four_rank_messages_accepted": True,
                    "four_build_failed": -1, "token": "private-token"}}

    monkeypatch.setattr(api, "get", lookup)
    with lock:
        r = client.get(PATH, params={"day": "2026-11-24"}, headers=HEADERS)
        assert lock.locked()
    assert requested == ["jobs:scheduled_report:2026-11-24:evening"]
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.json() == {"slot": "evening", "date": "2026-11-24", "state": "failed",
                        "started_at": "2026-11-24T11:31:17+00:00", "outcome": "failed",
                        "reason": "line_push_transport_uncertain", "top10_messages_accepted": 0}
    assert "private" not in r.text


def test_not_recorded_is_not_reported_as_failure(client, monkeypatch):
    monkeypatch.setattr(api, "get", lambda key, default: default)
    r = client.get(PATH, headers=HEADERS)
    assert r.json() == {"slot": "evening", "date": "2026-11-25", "state": "not_recorded"}
    assert r.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("override", [
    {"date": "2026-11-24"}, {"slot": "morning"}, {"source": "untrusted"}, {"mode": "preview"},
    {"outcome": "untrusted"}, {"outcome": []},
])
def test_mismatched_status_metadata_is_not_returned(client, monkeypatch, override):
    diag = {"slot": "evening", "date": "2026-11-25", "source": "http_scheduler", "mode": "send",
            "outcome": "top10_api_accepted", "reason": "private-reason", **override}
    monkeypatch.setattr(api, "get", lambda *a: {"state": "attempt_finished", "ranking_diagnostic": diag})
    r = client.get(PATH, headers=HEADERS)
    assert r.json() == {"slot": "evening", "date": "2026-11-25", "state": "attempt_finished"}


def test_storage_error_is_not_exposed(client, monkeypatch):
    def broken(*args):
        raise ValueError("private storage response")

    monkeypatch.setattr(api, "get", broken)
    r = client.get(PATH, headers=HEADERS)
    assert r.status_code == 503 and r.json() == {"detail": "Scheduler storage unavailable"}
    assert r.headers["cache-control"] == "no-store"
