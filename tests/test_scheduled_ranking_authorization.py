"""Check credential separation through the actual API without sending LINE."""
from fastapi.testclient import TestClient
import pytest

from app.api import scheduled_reports as api
from app.api.server import app

READ = "r" * 40
WRITE = "w" * 40
TRIGGER = "/internal/scheduled-reports/morning"
STATUS = TRIGGER + "/status"


def bearer(secret):
    return {"Authorization": f"Bearer {secret}"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("REPORT_STATUS_TOKEN", raising=False)
    monkeypatch.delenv("REPORT_SCHEDULER_TOKEN", raising=False)
    monkeypatch.setattr(api, "execute", lambda *a: pytest.fail("must not trigger LINE"))
    monkeypatch.setattr(api, "put", lambda *a: pytest.fail("must not write schedule state"))
    return TestClient(app)


def test_read_only_configuration_works_without_enabling_trigger(client, monkeypatch):
    monkeypatch.setenv("REPORT_STATUS_TOKEN", READ)
    response = client.get(STATUS, headers=bearer(READ))
    assert response.status_code == 200
    assert response.json()["state"] == "not_recorded"
    assert response.headers["cache-control"] == "no-store"
    response = client.post(TRIGGER, headers=bearer(READ))
    assert response.status_code == 503
    assert response.json()["detail"] == "Scheduler not configured"


def test_configured_credentials_cannot_cross_route_boundary(client, monkeypatch):
    monkeypatch.setenv("REPORT_STATUS_TOKEN", READ)
    monkeypatch.setenv("REPORT_SCHEDULER_TOKEN", WRITE)
    for auth in ({}, bearer(WRITE), bearer(READ + "x")):
        with monkeypatch.context() as patch:
            patch.setattr(api, "get_many", lambda *a: pytest.fail("unauthorized query must not read schedule storage"))
            response = client.get(STATUS, headers=auth)
        assert response.status_code == 401
        assert response.headers["cache-control"] == "no-store"
    assert client.get(STATUS, headers=bearer(READ)).status_code == 200
    assert client.post(TRIGGER, headers=bearer(READ)).status_code == 401
    # An authorized write request can reach slot validation, but writes nothing.
    assert client.post(TRIGGER + "-invalid", headers=bearer(WRITE)).status_code == 404


@pytest.mark.parametrize("read_secret", [None, "short", WRITE])
def test_missing_short_or_reused_read_secret_disables_only_status(client, monkeypatch, read_secret):
    monkeypatch.setenv("REPORT_SCHEDULER_TOKEN", WRITE)
    if read_secret is not None:
        monkeypatch.setenv("REPORT_STATUS_TOKEN", read_secret)
    monkeypatch.setattr(api, "get_many", lambda *a: pytest.fail("disabled query must not read schedule storage"))
    response = client.get(STATUS, headers=bearer(WRITE))
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"detail": "Ranking status not configured"}
    assert client.post(TRIGGER + "-invalid", headers=bearer(WRITE)).status_code == 404
