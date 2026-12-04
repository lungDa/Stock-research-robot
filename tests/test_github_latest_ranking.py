"""Verify latest GitHub send result stays distinct from immutable evidence."""
from datetime import datetime

from fastapi.testclient import TestClient
import pytest

from app.api.server import app
from app.db import get, put
from app.services import ranking_diagnostics as diag
from app.services.freshness import TAIPEI
from jobs import recommend

NOW = datetime(2026, 12, 4, 12, 46, 35, tzinfo=TAIPEI)
DAY = NOW.date().isoformat()
KEY = diag.github_latest_key("morning", DAY)
STATUS = "/internal/scheduled-reports/morning/status"
TOKEN = "s" * 40


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("REPORT_STATUS_TOKEN", TOKEN)
    monkeypatch.delenv("REPORT_SCHEDULER_TOKEN", raising=False)
    monkeypatch.setattr(recommend, "local_now", lambda: NOW)
    monkeypatch.setattr(recommend, "push", lambda *a: pytest.fail("no real LINE"))
    return TestClient(app, headers={"Authorization": "Bearer " + TOKEN})


def test_latest_git_run_changes_without_overwriting_first_acceptance(client, monkeypatch):
    sequence = iter([
        {"status": "sent", "top10_messages_accepted": 2, "four_rank_messages_accepted": 1,
         "messages": ["not safe to store"]},
        {"status": "already_sent"},
        recommend.RankingBlocked("line_push_transport_uncertain", "private error"),
        {"status": "preview"},
    ])

    def run(*a, **kw):
        value = next(sequence)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(recommend, "run", run)
    def cli(*args):
        return recommend.main(["--slot", "morning", *args])
    def view():
        return client.get(STATUS, params={"day": DAY}).json()

    assert cli("--send") == 0
    first = view()["first_top10_acceptance"]
    latest = view()["github_latest"]
    assert view()["state"] == "not_recorded"
    assert latest["outcome"] == "top10_api_accepted"
    assert latest["top10_messages_accepted"] == 2 and latest["four_rank_messages_accepted"] == 1
    assert latest["started_at"] == "2026-12-04T04:46:35+00:00"
    assert datetime.fromisoformat(latest["finished_at"]).utcoffset() is not None
    assert "not safe to store" not in str(get(KEY))

    assert cli("--send") == 0
    assert view()["github_latest"]["outcome"] == "already_sent"
    assert "top10_messages_accepted" not in view()["github_latest"]
    assert view()["first_top10_acceptance"] == first

    assert cli("--send") == 1
    latest = view()["github_latest"]
    assert latest["outcome"] == "failed" and latest["reason"] == "line_push_transport_uncertain"
    assert view()["first_top10_acceptance"] == first
    assert "private error" not in str(get(KEY))

    assert cli() == 0
    assert view()["github_latest"] == latest
    assert "github_latest" not in client.get(STATUS, params={"day": "2026-12-03"}).json()
    assert "github_latest" not in client.get(STATUS.replace("morning", "evening"), params={"day": DAY}).json()


@pytest.mark.parametrize("change", [{"source": "http_scheduler"}, {"slot": "evening"},
                                    {"date": "2026-12-03"}, {"mode": "preview"}, {"outcome": []}])
def test_github_latest_rejects_wrong_scope_or_outcome(client, change):
    put(KEY, {"diagnostic": {"source": "github", "slot": "morning", "date": DAY, "mode": "send",
                             "outcome": "failed", **change}})
    assert "github_latest" not in client.get(STATUS, params={"day": DAY}).json()


def test_projection_omits_unallowlisted_and_malformed_github_data(client):
    put(KEY, {"finished_at": "bad", "diagnostic": {"source": "github", "slot": "morning", "date": DAY,
         "mode": "send", "outcome": "failed", "reason": "private exception", "private": "payload",
         "top10_messages_accepted": True, "four_rank_messages_accepted": -2}})
    assert client.get(STATUS, params={"day": DAY}).json()["github_latest"] == {"outcome": "failed"}


def test_github_diagnostic_storage_failure_does_not_change_send_result(client, monkeypatch, caplog):
    def fail(*args):
        raise RuntimeError("private storage detail")
    monkeypatch.setattr(diag, "put", fail)
    monkeypatch.setattr(recommend, "run", lambda *a, **k: {"status": "sent", "top10_messages_accepted": 1})
    assert recommend.main(["--slot", "morning", "--send"]) == 0
    view = client.get(STATUS, params={"day": DAY}).json()
    assert view["first_top10_acceptance"]["messages_in_attempt"] == 1 and "github_latest" not in view
    assert "Latest GitHub ranking record unavailable" in caplog.text
    assert "private storage detail" not in caplog.text
