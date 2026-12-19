from datetime import datetime
import json
from types import SimpleNamespace

import pytest
from requests import ConnectionError, ReadTimeout, Response

from app.channels import line
from app.services.freshness import TAIPEI
from jobs import recommend

NOW = datetime(2026, 11, 25, 19, 31, tzinfo=TAIPEI)


def _response(status, *, accepted=False):
    response = Response()
    response.status_code = status
    response.url = "https://api.line.me/v2/bot/message/push"
    response._content = b"private simulated response"
    if accepted:
        response.headers["x-line-accepted-request-id"] = "fake-accepted-request"
    return response


def _setup(monkeypatch, *responses):
    store, requests = {}, []
    remaining = iter(responses)
    monkeypatch.setattr(line, "settings", SimpleNamespace(line_token="private-test-token"))
    monkeypatch.setattr(recommend, "get", store.get)
    monkeypatch.setattr(recommend, "put", store.__setitem__)
    monkeypatch.setattr(recommend, "claim", lambda k, v: k not in store and store.setdefault(k, v) is v)

    def post(url, *, json, headers, timeout):
        requests.append((url, json, headers["X-Line-Retry-Key"]))
        response = next(remaining)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(line.requests, "post", post)
    return store, requests


@pytest.mark.parametrize(("response", "reason"), [
    (_response(400), "line_push_request_rejected"),
    (_response(401), "line_push_auth_rejected"),
    (_response(403), "line_push_auth_rejected"),
    (_response(409), "line_push_conflict_unconfirmed"),
    (_response(429), "line_push_rate_or_quota_limited"),
    (_response(503), "line_push_server_uncertain"),
    (ReadTimeout("private simulated timeout"), "line_push_transport_uncertain"),
    (ConnectionError("private simulated connection error"), "line_push_transport_uncertain"),
])
def test_failed_delivery_records_category_but_remains_pending(monkeypatch, capsys, response, reason):
    store, requests = _setup(monkeypatch, response)
    monkeypatch.setattr(recommend, "run", lambda *a, **k: recommend.deliver(
        "private-user", "outbox", ["private message"], False, 100))
    with pytest.raises(recommend.RankingBlocked) as exc:
        recommend.run_with_diagnostics("evening", source="http_scheduler", dry_run=False, now=NOW)
    assert exc.value.reason == reason
    output = capsys.readouterr().out
    event = json.loads(output)
    assert event["outcome"] == "failed" and event["reason"] == reason
    assert all(v not in output for v in ("private", "fake-accepted-request", requests[0][2]))
    record = store["outbox"]["messages"][0]
    assert not record["sent"] and "acceptance" not in record
    assert len(requests) == 1 and record["retry_key"] == requests[0][2]


def test_timeout_reuses_saved_payload_and_key_then_confirms_accepted_conflict(monkeypatch):
    store, requests = _setup(monkeypatch, ReadTimeout("private uncertain result"), _response(409, accepted=True))
    with pytest.raises(recommend.RankingBlocked, match="LINE request"):
        recommend.deliver("private-user", "outbox", ["first immutable report"], False, 100)
    assert not store["outbox"]["messages"][0]["sent"]
    assert recommend.deliver("private-user", "outbox", ["newly rebuilt report"], False, 100) == 99
    assert requests[0] == requests[1]
    record = store["outbox"]["messages"][0]
    assert record["sent"] and record["acceptance"]["accepted_request_id"] == "fake-accepted-request"
    assert record["acceptance"]["delivery_status"] == "api_accepted_only"
    assert recommend.deliver("private-user", "outbox", [], False, 99) == 99
    assert len(requests) == 2
