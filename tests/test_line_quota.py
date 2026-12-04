from datetime import datetime
import json
from types import SimpleNamespace

import pytest
from requests import HTTPError

from app.channels import line
from app.services.freshness import TAIPEI
from jobs import recommend


class Response:
    def __init__(self, data=None, status=200, *, decode_error=False):
        self.data = data
        self.status_code = status
        self.decode_error = decode_error

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HTTPError("fake HTTP error")

    def json(self):
        if self.decode_error:
            raise ValueError("fake private response")
        return self.data


def _responses(monkeypatch, *responses, token="test-token"):
    monkeypatch.setattr(line, "settings", SimpleNamespace(line_token=token))
    steps = iter(responses)
    calls = []

    def mock_get(url, **kwargs):
        calls.append(url.rsplit("/message/", 1)[-1])
        assert kwargs["headers"]["Authorization"] == f"Bearer {token}"
        assert kwargs["timeout"] == (2, 4)
        return next(steps)

    monkeypatch.setattr(line.requests, "get", mock_get)
    monkeypatch.setattr(line.requests, "post", lambda *a, **k: pytest.fail("must not send LINE"))
    return calls


@pytest.mark.parametrize("limit,used,remaining", [(100, 80, 20), (100, 100, 0), (100, 101, 0), (0, 0, 0)])
def test_limited_quota_uses_confirmed_balance(monkeypatch, limit, used, remaining):
    calls = _responses(monkeypatch, Response({"type": "limited", "value": limit}), Response({"totalUsage": used}))
    assert line.quota() == remaining
    assert calls == ["quota", "quota/consumption"]


def test_no_target_limit_is_distinct_and_does_not_call_consumption(monkeypatch):
    calls = _responses(monkeypatch, Response({"type": "none"}))
    with pytest.raises(line.LineQuotaError) as exc:
        line.quota()
    assert exc.value.reason == "line_quota_no_target_limit"
    assert calls == ["quota"]


@pytest.mark.parametrize("target", [
    Response(["bad schema"]), Response({"type": "new-mode", "value": 200}),
    Response({"type": "limited"}), Response({"type": "limited", "value": True}),
    Response({"type": "limited", "value": -1}), Response({"type": "limited", "value": "100"}),
    Response(decode_error=True), Response({"type": "limited", "value": 100}, status=204),
])
def test_malformed_target_does_not_authorize_sending(monkeypatch, target):
    calls = _responses(monkeypatch, target)
    with pytest.raises(line.LineQuotaError) as exc:
        line.quota()
    assert exc.value.reason == "line_quota_invalid_response"
    assert calls == ["quota"]


@pytest.mark.parametrize("consumption", [
    Response({}), Response({"totalUsage": None}), Response({"totalUsage": -1}),
    Response({"totalUsage": 1.5}), Response(decode_error=True),
])
def test_missing_or_invalid_usage_never_defaults_to_zero(monkeypatch, consumption):
    calls = _responses(monkeypatch, Response({"type": "limited", "value": 100}), consumption)
    with pytest.raises(line.LineQuotaError) as exc:
        line.quota()
    assert exc.value.reason == "line_quota_invalid_response"
    assert calls == ["quota", "quota/consumption"]


def test_missing_token_has_no_http_call(monkeypatch):
    calls = _responses(monkeypatch, token="")
    with pytest.raises(line.LineQuotaError) as exc:
        line.quota()
    assert exc.value.reason == "line_quota_token_missing"
    assert calls == []


def test_http_429_retains_transport_failure_and_skips_consumption(monkeypatch):
    calls = _responses(monkeypatch, Response(status=429))
    with pytest.raises(HTTPError):
        line.quota()
    assert calls == ["quota"]


def test_top10_diagnostic_propagates_no_target_limit_without_calling_push(monkeypatch, capsys):
    calls = _responses(monkeypatch, Response({"type": "none"}))

    def before_delivery(*args, **kwargs):
        recommend._line_request("line_quota_unavailable", line.quota)
        pytest.fail("worker must not continue to delivery with unknown quota")

    monkeypatch.setattr(recommend, "run", before_delivery)
    now = datetime(2026, 11, 25, 19, 31, tzinfo=TAIPEI)
    with pytest.raises(recommend.RankingBlocked):
        recommend.run_with_diagnostics("evening", source="http_scheduler", dry_run=False, now=now)
    event = json.loads(capsys.readouterr().out)
    assert event["reason"] == "line_quota_no_target_limit" and event["outcome"] == "failed"
    assert "test-token" not in json.dumps(event)
    assert calls == ["quota"]
