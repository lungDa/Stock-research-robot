import io
import json
import sys
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

import pytest

from scripts import check_ranking_status as cli


DAY = "2026-12-04"
TOKEN = "t" * 64


class Response(io.BytesIO):
    status = 200


def respond(slot, **overrides):
    return Response(json.dumps({"date": DAY, "slot": slot, "state": "not_recorded", **overrides}).encode())


class Opener:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def open(self, req, timeout):
        self.calls.append(req)
        assert timeout == cli.TIMEOUT_SECONDS
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture(autouse=True)
def isolated_secret(monkeypatch):
    monkeypatch.setenv("REPORT_STATUS_TOKEN", TOKEN)


def test_default_reads_both_and_formats_taipei_without_confusing_status(monkeypatch, capsys):
    from datetime import datetime

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 4, tzinfo=tz)

    # UTC is still December 3 when this fixture reaches local midnight.
    monkeypatch.setattr(cli, "datetime", Clock)
    opener = Opener([
        respond("morning", first_top10_acceptance={
            "recorded_at": "2026-12-04T04:46:35+00:00", "source": "github", "messages_in_attempt": 2,
        }, ignored="private body"),
        respond("evening", state="attempt_finished", outcome="already_sent"),
    ])
    monkeypatch.setattr(cli, "build_opener", lambda *a: opener)
    assert cli.main([]) == 0
    out = capsys.readouterr()
    assert "2026-12-04 12:46:35（台北）｜GitHub｜2 則" in out.out
    assert "相對預定 11:30（台北）：晚 76 分 35 秒" in out.out
    assert out.out.count("相對預定") == 1
    assert "沒有 API 排程紀錄" in out.out
    assert "沒有首次受理紀錄，不代表未發送" in out.out
    assert "不代表手機收到或已讀" in out.out and not out.err
    assert "private body" not in out.out and TOKEN not in out.out + out.err
    for slot, req in zip(cli.SLOTS, opener.calls, strict=True):
        url = urlsplit(req.full_url)
        assert url.scheme == "https" and url.netloc == "stock-research-robot.onrender.com"
        assert url.path == f"/internal/scheduled-reports/{slot}/status"
        assert parse_qs(url.query) == {"day": [DAY]}
        assert req.get_method() == "GET" and req.get_header("Authorization") == "Bearer " + TOKEN
        assert TOKEN not in req.full_url


def test_partial_failure_keeps_success_and_hides_raw_error(monkeypatch, capsys):
    err = urllib.error.HTTPError(cli.ORIGIN, 401, TOKEN, {}, io.BytesIO(TOKEN.encode()))
    opener = Opener([err, respond("evening")])
    monkeypatch.setattr(cli, "build_opener", lambda *a: opener)
    assert cli.main(["--day", DAY]) == 1
    out = capsys.readouterr()
    assert "早報｜唯讀憑證不正確（401）" in out.err
    assert "晚報" in out.out
    assert TOKEN not in out.out + out.err


@pytest.mark.parametrize("raw", [
    b"<html>", b" " * (cli.MAX_BYTES + 1),
    b'{"slot":"evening","date":"2026-12-04","state":"not_recorded"}',
    b'{"slot":"morning","date":"2026-12-03","state":"not_recorded"}',
    b'{"slot":"morning","date":"2026-12-04","state":[]}',
])
def test_malformed_or_wrong_scope_response_is_not_reported_as_missing(raw, monkeypatch, capsys):
    monkeypatch.setattr(cli, "build_opener", lambda *a: Opener([Response(raw)]))
    assert cli.main(["--day", DAY, "--slot", "morning"]) == 1
    out = capsys.readouterr()
    assert not out.out and out.err
    if raw.strip():
        assert raw.decode().strip() not in out.err


def test_selected_day_and_hidden_prompt(monkeypatch, capsys):
    monkeypatch.delenv("REPORT_STATUS_TOKEN")
    monkeypatch.setattr(sys, "stdin", type("TTY", (), {"isatty": lambda _: True})())
    monkeypatch.setattr(cli.getpass, "getpass", lambda message: TOKEN)
    opener = Opener([respond("morning")])
    monkeypatch.setattr(cli, "build_opener", lambda *a: opener)
    assert cli.main(["--day", DAY, "--slot", "morning"]) == 0
    assert len(opener.calls) == 1
    assert TOKEN not in capsys.readouterr().out


def test_no_token_in_noninteractive_mode_does_not_open_network(monkeypatch, capsys):
    monkeypatch.delenv("REPORT_STATUS_TOKEN")
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(cli, "build_opener", lambda *a: pytest.fail("must not call server"))
    assert cli.main(["--day", DAY]) == 2
    assert "REPORT_STATUS_TOKEN" in capsys.readouterr().err


def test_invalid_day_rejected_before_opening_network(monkeypatch):
    monkeypatch.setattr(cli, "build_opener", lambda *a: pytest.fail("must not call server"))
    with pytest.raises(SystemExit) as e:
        cli.main(["--day", "2026-02-30"])
    assert e.value.code == 2


def test_real_opener_does_not_follow_redirect(monkeypatch, capsys):
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(302 if len(requests) == 1 else 200)
            self.send_header("Location", "/unexpected-target")
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        monkeypatch.setattr(cli, "ORIGIN", f"http://127.0.0.1:{server.server_port}")
        try:
            assert cli.main(["--day", DAY, "--slot", "morning"]) == 1
        finally:
            server.shutdown()
            worker.join(timeout=2)
    assert requests == [f"/internal/scheduled-reports/morning/status?day={DAY}"]
    assert "拒絕轉址" in capsys.readouterr().err


def test_naive_acceptance_timestamp_is_not_reported_as_taipei(monkeypatch, capsys):
    response = respond("morning", first_top10_acceptance={
        "source": "github", "recorded_at": "2026-12-04T04:46:35", "messages_in_attempt": 2,
    })
    monkeypatch.setattr(cli, "build_opener", lambda *a: Opener([response]))
    assert cli.main(["--day", DAY, "--slot", "morning"]) == 1
    assert "時間有誤" in capsys.readouterr().err


@pytest.mark.parametrize(("slot", "recorded_at", "expected"), [
    ("evening", "2026-12-04T11:30:00Z", "相對預定 19:30（台北）：同一時間"),
    ("evening", "2026-12-04T11:29:58+00:00", "相對預定 19:30（台北）：早 2 秒"),
    ("evening", "2026-12-04T11:30:00.250000+00:00", "相對預定 19:30（台北）：晚不到 1 秒"),
    ("evening", "2026-12-04T16:00:01+00:00", "紀錄日期不同，不判定時間差"),
    ("morning", "2026-12-03T23:59:00+00:00", "相對預定 11:30（台北）：早 211 分 0 秒"),
    ("morning", "2026-12-04T04:30:00+01:00", "相對預定 11:30（台北）：同一時間"),
])
def test_timing_uses_taipei_day_and_slot(slot, recorded_at, expected, monkeypatch, capsys):
    response = respond(slot, first_top10_acceptance={
        "source": "http_scheduler", "recorded_at": recorded_at, "messages_in_attempt": 1,
    })
    monkeypatch.setattr(cli, "build_opener", lambda *a: Opener([response]))
    assert cli.main(["--day", DAY, "--slot", slot]) == 0
    out = capsys.readouterr()
    assert expected in out.out
    assert "API 排程｜1 則" in out.out and not out.err


def test_client_due_times_match_http_scheduler():
    from app.api.scheduled_reports import DUE

    assert {slot: (at.hour, at.minute) for slot, at in cli.DUE_TIMES.items()} == {
        slot: DUE[slot] for slot in ("morning", "evening")
    }


def test_cli_shows_latest_github_failure_separately_from_first_evidence(monkeypatch, capsys):
    response = respond("morning", github_latest={
        "outcome": "failed", "top10_messages_accepted": 1, "finished_at": "2026-12-04T04:49:00+00:00",
        "reason": "internal text not for display",
    }, first_top10_acceptance={
        "source": "github", "recorded_at": "2026-12-04T04:46:35+00:00", "messages_in_attempt": 2,
    })
    monkeypatch.setattr(cli, "build_opener", lambda *a: Opener([response]))
    assert cli.main(["--day", DAY, "--slot", "morning"]) == 0
    output = capsys.readouterr().out
    assert "GitHub 最近一次排名：執行失敗｜本次確認 1 則 Top 10｜2026-12-04 12:49:00" in output
    assert "首次記錄 LINE 受理：2026-12-04 12:46:35（台北）｜GitHub｜2 則" in output
    assert "internal text" not in output


def test_cli_does_not_hide_four_mode_failure_when_top10_accepted(monkeypatch, capsys):
    response = respond("morning", github_latest={
        "outcome": "top10_api_accepted", "top10_messages_accepted": 2, "four_build_failed": 1,
    })
    monkeypatch.setattr(cli, "build_opener", lambda *a: Opener([response]))
    assert cli.main(["--day", DAY, "--slot", "morning"]) == 0
    assert "LINE 已受理 Top 10｜本次確認 2 則 Top 10｜四模式建置失敗 1 項" in capsys.readouterr().out
