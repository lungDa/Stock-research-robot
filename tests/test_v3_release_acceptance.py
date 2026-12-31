"""Release-candidate boot, opt-in, and restart checks over local HTTP only."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from app.release import VERSION
from tests.test_v3_shadow_regression import ADMIN, OTHER, _snapshot

ROOT = Path(__file__).resolve().parents[1]
ADMIN_TOKEN, USER_TOKEN = "a" * 24, "b" * 24
BOOT = """
import ipaddress
import socket
import sys

def guard(event, args):
    if event in ('socket.connect', 'socket.sendto'):
        address = args[1]
        if not isinstance(address, tuple) or not ipaddress.ip_address(address[0]).is_loopback:
            raise PermissionError('release smoke test: external socket denied')
    elif event in ('socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyaddr'):
        if args[0] not in (None, 'localhost', '127.0.0.1', '::1'):
            raise PermissionError('release smoke test: external DNS denied')

sys.addaudithook(guard)
import uvicorn
listener = socket.socket(fileno=int(sys.argv[1]))
server = uvicorn.Server(uvicorn.Config('app.api.server:app', lifespan='on', log_level='warning'))
server.run(sockets=[listener])
"""


@contextmanager
def _candidate(root, db, label, *, manager=False, research=False):
    """Run the deployment ASGI app in an independent process and clean it up."""
    env = {
        "PATH": os.defpath, "HOME": str(root), "TMPDIR": str(root),
        "PYTHON_DOTENV_DISABLED": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1", "DATABASE_URL": "sqlite:///" + str(db),
        "USER_TOKENS_JSON": json.dumps({ADMIN_TOKEN: ADMIN, USER_TOKEN: OTHER}),
        "ALLOW_LEGACY_TOKEN_LOGIN": "1",
        "AGENT_MANAGER_ENABLED": "1" if manager else "0",
        "AGENT_MANAGER_RESEARCH": "1" if research else "0",
    }
    log_path = root / (label + ".log")
    with log_path.open("wb") as log:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(16)
            port = listener.getsockname()[1]
            interpreter = os.getenv("V3_ACCEPTANCE_API_PYTHON") or sys.executable
            process = subprocess.Popen(
                [interpreter, "-c", BOOT, str(listener.fileno())],
                cwd=ROOT, env=env, pass_fds=(listener.fileno(),), stdout=log, stderr=log,
            )
        try:
            base = f"http://127.0.0.1:{port}"
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    break
                try:
                    code, body = _request(base, "/health")
                    if code == 200 and body.get("status") == "ok":
                        break
                except (URLError, TimeoutError, ConnectionError):
                    pass
                time.sleep(0.05)
            else:
                raise AssertionError("candidate startup timed out:\n" + log_path.read_text()[-4000:])
            if process.poll() is not None:
                raise AssertionError("candidate exited during startup:\n" + log_path.read_text()[-4000:])
            yield base
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=8)


def _request(base, path, *, token=None, payload=None):
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    data = None
    if payload is not None:
        data = json.dumps(payload, allow_nan=False).encode()
        headers["Content-Type"] = "application/json"
    req = Request(base + path, data=data, headers=headers)
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(req, timeout=12) as response:
            return response.status, json.load(response)
    except HTTPError as exc:
        with exc:
            return exc.code, json.load(exc)


def _verify_health(base):
    code, body = _request(base, "/health")
    assert code == 200 and body["status"] == "ok" and set(body) <= {"status", "rss_mb"}
    status, ready = _request(base, "/ready")
    assert status == 200 and {k: ready[k] for k in ("status", "database")} == {"status": "ok", "database": "ok"}
    assert set(ready) <= {"status", "database", "database_ms", "rss_mb"}
    assert _request(base, "/version") == (200, {"version": VERSION})


def _paper_counts(db):
    with closing(sqlite3.connect(db)) as connection, connection:
        return [connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("paper_accounts", "paper_orders", "paper_executions")]


def test_release_candidate_restart_and_shadow_boundaries(tmp_path):
    db = tmp_path / "candidate.db"
    route = "/admin/agents/run/research"
    payload = _snapshot()

    # Even if the research toggle is set, the parent opt-in must remain off.
    with _candidate(tmp_path, db, "default-off", research=True) as base:
        _verify_health(base)
        assert _request(base, "/admin/agents/overview", token=ADMIN_TOKEN)[0] == 404
        assert _request(base, route, token=ADMIN_TOKEN, payload=payload)[0] == 404
        created = _request(base, "/watchlist", token=USER_TOKEN, payload={"symbol": "2330.TW"})
        assert created == (200, {"symbol": "2330.TW"})

    # Only this SQLite database receives a synthetic, initialized identity.
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "INSERT INTO ai_admin_bootstrap (id, designated_user, designated_line_user_id, initialized)"
            " VALUES (1, ?, ?, 1)", (ADMIN, ADMIN),
        )
    before = _paper_counts(db)
    assert before == [0, 0, 0]

    with _candidate(tmp_path, db, "manager-only", manager=True) as base:
        _verify_health(base)
        assert _request(base, "/admin/agents/overview")[0] == 401
        status, overview = _request(base, "/admin/agents/overview", token=ADMIN_TOKEN)
        assert status == 200 and overview["execution_allowed"] is False
        assert next(row for row in overview["agents"] if row["name"] == "research")["enabled"] is False
        assert _request(base, route, token=ADMIN_TOKEN, payload=payload)[0] == 503

    with _candidate(tmp_path, db, "shadow-on", manager=True, research=True) as base:
        _verify_health(base)
        assert _request(base, route, token=USER_TOKEN, payload=payload)[0] == 403
        status, report = _request(base, route, token=ADMIN_TOKEN, payload=payload)
        assert status == 200 and report["execution_allowed"] is False
        replay = report["report"]["intraday_replay"]
        assert replay["tradable"] is False
        assert replay["exit_performance"]["cohort"]["matched_signals"] == 1
        assert len(replay["exit_performance"]["by_slippage_bps_per_side"]["10"]) == 23
        assert "source_url" not in replay and "bars" not in replay and "backtest" not in replay
        assert _request(base, "/watchlist", token=USER_TOKEN) == (200, ["2330.TW"])

    # Disable by restart, not by a database migration or reversion.
    with _candidate(tmp_path, db, "off-restart", research=True) as base:
        _verify_health(base)
        assert _request(base, route, token=ADMIN_TOKEN, payload=payload)[0] == 404
        assert _request(base, "/watchlist", token=USER_TOKEN) == (200, ["2330.TW"])
    assert _paper_counts(db) == before
