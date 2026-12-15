from contextlib import contextmanager
from datetime import datetime
import json

import pytest
from requests.exceptions import ReadTimeout

from app.day_trader import reporting
from app.providers import universe
from app.services.freshness import TAIPEI
from jobs import recommend, refresh_universe

NOW = datetime(2026, 11, 25, 19, 31, tzinfo=TAIPEI)


@pytest.fixture
def worker(monkeypatch):
    storage, pushes = {}, []
    monkeypatch.setattr(recommend, "init_db", lambda: None)
    monkeypatch.setattr(recommend, "is_session", lambda day: True)
    monkeypatch.setattr(recommend, "member_users", lambda: ["test-person"])
    monkeypatch.setattr(recommend, "can_use_personal", lambda user: True)
    monkeypatch.setattr(recommend, "preferences", lambda user: {"enabled": True})
    monkeypatch.setattr(recommend, "get", storage.get)
    monkeypatch.setattr(recommend, "put", storage.__setitem__)
    monkeypatch.setattr(recommend, "quota", lambda: 100)
    monkeypatch.setattr(recommend, "target_day", lambda day, slot: day)
    monkeypatch.setattr(recommend, "local_now", lambda: NOW)
    monkeypatch.setattr(reporting, "preferences", lambda user: {"enabled": True})
    monkeypatch.setattr(reporting, "refresh_cached", lambda *a, **k: {"rankings": {"sample": ["one"]}})
    monkeypatch.setattr(reporting, "summary", lambda *a: "four-mode report")
    monkeypatch.setattr(refresh_universe, "build", lambda: None)
    monkeypatch.setattr(universe, "load", lambda: ["2330.TW", "6488.TWO"])
    monkeypatch.setattr(recommend, "ranking_snapshots", lambda target: {
        market: {symbol: {"date": str(target)}, "_meta": {"complete": True}}
        for market, symbol in [("TW", "2330"), ("TWO", "6488")]
    })
    monkeypatch.setattr(recommend, "collect", lambda *a: ([], {}))
    monkeypatch.setattr(recommend, "settings_for", lambda user: {})
    monkeypatch.setattr(recommend, "rank", lambda *a: {"items": [], "matched": 0, "round": 0})
    monkeypatch.setattr(recommend, "messages", lambda report: ["top10 report"])

    def push(user, message, key):
        pushes.append((message, key))
        return {"delivery_status": "api_accepted_only"}

    @contextmanager
    def lease(*a, **k):
        yield True

    monkeypatch.setattr(recommend, "push", push)
    monkeypatch.setattr(recommend, "leased", lease)
    return storage, pushes


def _event(capsys):
    return next(json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"'))


@pytest.mark.parametrize("failed_stage", ["refresh_cached", "summary"])
def test_four_build_failure_does_not_block_top10_and_recovery_does_not_resend(
        worker, monkeypatch, capsys, failed_stage):
    store, pushes = worker
    original = getattr(reporting, failed_stage)

    def bad(*a, **k):
        raise ValueError("private simulated ranking failure")

    monkeypatch.setattr(reporting, failed_stage, bad)
    report = recommend.run_with_diagnostics("evening", source="http_scheduler", dry_run=False, now=NOW)
    event = _event(capsys)
    assert report["status"] == "partial" and report["four_build_failed"] == 1
    assert event["outcome"] == "top10_api_accepted" and event["four_build_failed"] == 1
    assert "private" not in json.dumps(event)
    assert [x[0] for x in pushes] == ["top10 report"]
    assert not any(key.startswith("four_rankings:outbox:") for key in store)

    monkeypatch.setattr(reporting, failed_stage, original)
    report = recommend.run_with_diagnostics("evening", source="http_scheduler", dry_run=False, now=NOW)
    assert report["status"] == "sent" and report["four_build_failed"] == 0
    assert report["top10_messages_accepted"] == 0 and report["four_rank_messages_accepted"] == 1
    assert [x[0] for x in pushes] == ["top10 report", "four-mode report"]


def test_partial_build_returns_nonzero_for_cli_but_preserves_top10(worker, monkeypatch, capsys):
    def bad(*a, **k):
        raise RuntimeError("simulation")
    monkeypatch.setattr(reporting, "refresh_cached", bad)
    assert recommend.main(["--slot", "evening", "--send"]) == 1
    assert _event(capsys)["four_build_failed"] == 1
    assert [x[0] for x in worker[1]] == ["top10 report"]


def test_four_line_transport_failure_is_not_swallowed(worker, monkeypatch):
    sent = []

    def fail(user, message, key):
        sent.append(message)
        raise ReadTimeout("network uncertainty")

    monkeypatch.setattr(recommend, "push", fail)
    with pytest.raises(recommend.RankingBlocked) as exc:
        recommend.run("evening", dry_run=False, now=NOW)
    assert exc.value.reason == "line_push_transport_uncertain"
    assert sent == ["four-mode report"]


def test_slow_top10_build_crossing_taipei_midnight_cannot_send(worker, monkeypatch, capsys):
    from datetime import timezone
    store, pushes = worker
    start = NOW.replace(hour=23, minute=59)
    # 16:00 UTC on the same UTC day is midnight on the following Taipei day.
    after = NOW.replace(hour=16, minute=0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(recommend, "local_now", lambda: clock[0])
    monkeypatch.setattr(reporting, "preferences", lambda user: {"enabled": False})

    def slow(*args):
        clock[0] = after
        return [], {}

    monkeypatch.setattr(recommend, "collect", slow)
    with pytest.raises(recommend.RankingBlocked) as exc:
        recommend.run_with_diagnostics("evening", source="http_scheduler", dry_run=False,
                                       now=start, catch_up=True)
    event = _event(capsys)
    assert exc.value.reason == event["reason"] == "send_window_expired"
    assert event["date"] == "2026-11-25"
    assert pushes == [] and not store


def test_midnight_between_two_pushes_preserves_first_acceptance_and_second_pending(worker, monkeypatch):
    store, pushes = worker
    start = NOW.replace(hour=23, minute=59)
    clock = [start]
    monkeypatch.setattr(recommend, "local_now", lambda: clock[0])
    monkeypatch.setattr(reporting, "preferences", lambda user: {"enabled": False})
    # An outbox written before cards (summary and stocks as separate pushes).
    store["recommendations:outbox:2026-11-25:evening:test-person"] = {
        "created_at": __import__("time").time(),
        "messages": [{"text": "first", "retry_key": "k1", "sent": False},
                     {"text": "second", "retry_key": "k2", "sent": False}]}

    def first_push(user, message, key):
        pushes.append((message, key))
        clock[0] = start.replace(day=26, hour=0, minute=0)
        return {"delivery_status": "api_accepted_only"}

    monkeypatch.setattr(recommend, "push", first_push)
    with pytest.raises(recommend.RankingBlocked) as exc:
        recommend.run("evening", dry_run=False, now=start, catch_up=True)
    assert exc.value.reason == "send_window_expired"
    entries = store["recommendations:outbox:2026-11-25:evening:test-person"]["messages"]
    assert pushes == [("first", entries[0]["retry_key"])]
    assert entries[0]["sent"] and not entries[1]["sent"]
    assert entries[0]["acceptance"]["delivery_status"] == "api_accepted_only"


@pytest.mark.parametrize("catch_up", [False, True])
def test_existing_same_day_window_is_rechecked_after_build(worker, monkeypatch, catch_up):
    store, pushes = worker
    clock = [NOW]
    monkeypatch.setattr(recommend, "local_now", lambda: clock[0])
    monkeypatch.setattr(reporting, "preferences", lambda user: {"enabled": False})

    def slow(*a):
        clock[0] = NOW.replace(hour=20, minute=30)
        return [], {}

    monkeypatch.setattr(recommend, "collect", slow)
    if catch_up:
        assert recommend.run("evening", dry_run=False, now=NOW, catch_up=True)["status"] == "sent"
        assert [text for text, key in pushes] == ["top10 report"]
    else:
        with pytest.raises(recommend.RankingBlocked) as exc:
            recommend.run("evening", dry_run=False, now=NOW, catch_up=False)
        assert exc.value.reason == "send_window_expired"
        assert not pushes and not store
