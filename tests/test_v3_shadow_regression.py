"""Cross-system regression using the real app entry points and isolated fixtures."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import socket
import time
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
import requests
from streamlit.testing.v1 import AppTest

from app.agents.manager_review import ReviewStore, safe_report
from app.agents.supervisor import Supervisor
from app.api import agent_manager
from app.api.agent_mount import mount_agent_manager
from app.api.server import app
from app.channels import line
from app.config import settings
from app.db import Base, Session, engine, put
from app.day_trader.access_models import AdminBootstrap
from app.services.market_coverage import REGISTRY_SOURCES
from tests.test_api import A, B, signed
from tests.test_holding_periods import sample
from tests.test_improvements import quote

ADMIN = "U" + "1" * 32
OTHER = "U" + "2" * 32
AS_OF = datetime(2026, 11, 26, 12, tzinfo=timezone.utc)
SYMBOL = "6488.TWO"


@pytest.fixture
def isolated_network(monkeypatch):
    assert engine.dialect.name == "sqlite"
    calls = []
    def deny(*args, **kwargs):
        calls.append("outbound network")
        raise AssertionError("Regression test must never access external services")
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    yield
    assert calls == []


def _snapshot():
    start = AS_OF.replace(hour=1, minute=10)
    bars = [
        {"symbol": SYMBOL, "completed": True, "end": (start + timedelta(minutes=5 * i)).isoformat(),
         "open": row.open, "high": row.high, "low": row.low, "close": row.close, "volume": row.volume}
        for i, row in enumerate(sample())
    ]
    return {
        "symbol": SYMBOL,
        "quote": {"symbol": SYMBOL, "kind": "STOCK", "price": 100, "date": "2026-11-26", "pe": 20},
        "documents": {"recommendations:calendar:2026": {"year": 2026, "closed": [], "opened": []}},
        "intraday_replay": {"symbol": SYMBOL, "source_url": "https://www.tpex.org.tw/fixture-private-path",
                            "bars": bars},
    }


def _database_snapshot():
    with Session() as db:
        return {table.name: sorted((tuple(row) for row in db.execute(table.select())), key=repr)
                for table in Base.metadata.sorted_tables}


def test_shadow_worker_summary_reaches_authorized_api_without_execution(monkeypatch, isolated_network):
    monkeypatch.setattr(settings, "users_json", json.dumps({"a" * 24: ADMIN, "b" * 24: OTHER}))
    monkeypatch.setattr(settings, "login_channel_id", "")
    monkeypatch.delenv("AGENT_MANAGER_ENABLED", raising=False)
    api = FastAPI()
    assert not mount_agent_manager(api)
    monkeypatch.setenv("AGENT_MANAGER_ENABLED", "1")
    monkeypatch.setenv("AGENT_MANAGER_RESEARCH", "1")
    assert mount_agent_manager(api)
    monkeypatch.setattr(agent_manager, "STORE", ReviewStore())
    with Session.begin() as db:
        db.add(AdminBootstrap(id=1, designated_user=ADMIN, designated_line_user_id=ADMIN, initialized=True))
    before = _database_snapshot()

    path = "/admin/agents/run/research"
    payload = _snapshot()
    with TestClient(api) as client:
        assert client.post(path, json=payload).status_code == 401
        assert client.post(path, headers=B, json=payload).status_code == 403
        assert not agent_manager.STORE.sessions

        result = client.post(path, headers=A, json=payload)
        assert result.status_code == 200
        body = result.json()
        report = body["report"]
        assert body["execution_allowed"] is report["execution_allowed"] is False
        replay = report["intraday_replay"]
        assert replay["tradable"] is False and replay["scope"] == "historical_5m_replay"
        assert replay["samples"] == 33 and replay["signal"] in {"BREAKOUT_WATCH", "NO_SIGNAL"}
        performance = replay["exit_performance"]
        assert performance["tradable"] is False
        assert performance["cohort"]["matched_signals"] == 1
        assert set(performance["by_slippage_bps_per_side"]) == {"0", "5", "10"}
        for panel in performance["by_slippage_bps_per_side"].values():
            assert len(panel) == 23
            assert all(row["trades"] == 1 for row in panel.values())
        assert set(replay) == {"scope", "signal", "tradable", "samples", "as_of", "exit_performance"}
        assert "fixture-private-path" not in result.text
        assert "signal_ends_utc" not in performance["cohort"]

        bare_payload = {key: value for key, value in payload.items() if key != "intraday_replay"}
        baseline = client.post(path, headers=A, json=bare_payload).json()["report"]
        assert "intraday_replay" not in baseline and baseline["factors"] == report["factors"]
        assert baseline["input_digest"] != report["input_digest"]

        monkeypatch.setenv("AGENT_MANAGER_UI_ENABLED", "1")
        posts = []
        def adapter(method, route, **kwargs):
            if method == "POST":
                posts.append(route)
            response = client.request(method, route, headers=A, **kwargs)
            assert response.status_code == 200
            return response.json()
        ui = AppTest.from_string(
            "import streamlit as st\n"
            "from app.ui.agent_manager import render\n"
            "render(st.session_state['fixture_api'], True, True)\n",
            default_timeout=20,
        )
        ui.session_state["fixture_api"] = adapter
        ui.session_state["token"] = "fixture-session"
        ui.run()
        ui.button(key="agent_manager_overview").click().run()
        ui.text_input(key="agent_manager_symbol").set_value(SYMBOL)
        ui.text_area(key="agent_manager_quote").set_value(json.dumps(payload["quote"]))
        ui.text_area(key="agent_manager_research_docs").set_value(json.dumps(payload["documents"]))
        ui.text_area(key="agent_manager_intraday_replay").set_value(json.dumps(payload["intraday_replay"]))
        ui.checkbox(key="agent_manager_enable_research").check().run()
        ui.button(key="agent_manager_run").click().run()
        assert not ui.exception
        assert any(h.value == "五分鐘回測摘要" for h in ui.subheader)
        assert len(ui.dataframe[-1].value) == 23
        assert "出場策略" in ui.dataframe[-1].value.columns
        ui.selectbox(key="agent_manager_replay_cost").select("5").run()
        assert not ui.exception and posts == [path]

        payload["intraday_replay"]["bars"][0]["completed"] = False
        invalid = client.post(path, headers=A, json=payload).json()["report"]["intraday_replay"]
        assert invalid == {"scope": "historical_5m_replay", "signal": "INSUFFICIENT_DATA", "tradable": False}
    assert _database_snapshot() == before


def test_projection_drops_unexpected_fields_and_fails_closed_on_untrusted_values(isolated_network):
    raw = Supervisor(enabled=True).research(is_admin=True, now=AS_OF, **_snapshot())
    replay = raw["intraday_replay"]
    panels = replay["exit_performance"]["by_slippage_bps_per_side"]
    panels["0"]["unknown-strategy-user-text"] = deepcopy(panels["0"]["next_bar"])
    panels["0"]["next_bar"]["untrusted_text"] = "not for public output"
    clean = safe_report({"report": raw})["report"]["intraday_replay"]
    fixed_panel = clean["exit_performance"]["by_slippage_bps_per_side"]["0"]
    assert "unknown-strategy-user-text" not in fixed_panel
    assert "untrusted_text" not in fixed_panel["next_bar"]
    assert "source_url" not in clean
    panels["0"]["next_bar"]["net_twd"] = "not a number, don't disclose this"
    assert "exit_performance" not in safe_report({"report": raw})["report"]["intraday_replay"]
    replay["tradable"] = True
    assert "intraday_replay" not in safe_report({"report": raw})["report"]


def test_line_and_streamlit_share_market_identity_with_existing_api(monkeypatch, taiwan_market,
                                                                 isolated_network):
    monkeypatch.setattr(settings, "users_json", json.dumps({"a" * 24: "Ualice", "b" * 24: "Ubob"}))
    monkeypatch.setattr(settings, "login_channel_id", "")
    for market, code in (("TW", "2330"), ("TWO", "6488")):
        put("official:catalog:" + market, {
            "at": time.time(), "source": REGISTRY_SOURCES[market],
            "scope": "OFFICIAL_COMPANY_REGISTRY", "data": {code: {"kind": "STOCK", "name": "測試" + code}},
        })
    put("annual:query_result:" + SYMBOL, {"at": time.time(), "state": "cached", "message": "測試快取"})
    put("quote:" + SYMBOL, quote(SYMBOL))
    sent = []
    def fake_send(endpoint, payload, retry_key=None):
        sent.append((endpoint, payload, retry_key))
        assert endpoint == "reply"
    monkeypatch.setattr(line, "send", fake_send)

    with TestClient(app) as client:
        body = client.get("/health").json()
        assert body["status"] == "ok" and set(body) <= {"status", "rss_mb"}
        public_quote = client.get("/public/quote/6488.TW")
        assert public_quote.status_code == 200 and public_quote.json()["symbol"] == SYMBOL
        for user in (A, B):
            response = client.post("/watchlist", headers=user, json={"symbol": "6488.TW"})
            assert response.status_code == 200 and response.json()["symbol"] == SYMBOL
        event = {"type": "message", "webhookEventId": "v3-regression-1",
                 "source": {"type": "user", "userId": "Ualice"}, "replyToken": "fixture-reply",
                 "message": {"type": "text", "text": "取消追蹤6488"}}
        body, headers = signed({"events": [event]})
        for _ in range(2):
            assert client.post("/line/webhook", content=body, headers=headers).status_code == 200
        assert client.get("/watchlist", headers=A).json() == []
        assert client.get("/watchlist", headers=B).json() == [SYMBOL]

        def request(method, url, **kwargs):
            kwargs.pop("timeout", None)
            return client.request(method, urlsplit(url).path, **kwargs)
        monkeypatch.setattr(requests, "request", request)
        monkeypatch.setattr(requests, "get", lambda url, **kwargs: request("GET", url, **kwargs))
        ui = AppTest.from_file(Path(__file__).resolve().parents[1] / "streamlit_app.py", default_timeout=15).run()
        assert not ui.exception
        ui.text_input(key="query_symbol").set_value("6488.TW")
        ui.button(key="FormSubmitter:query-分析").click().run()
        assert not ui.exception
        assert ui.session_state["result"]["symbol"] == SYMBOL
        assert ui.session_state["download_result"]["state"] == "cached"
        assert ui.session_state["download_result"]["symbol"] == SYMBOL
        assert any(SYMBOL in heading.value for heading in ui.subheader)

    (endpoint, reply, retry_key), = sent
    assert endpoint == "reply" and retry_key is None
    assert reply["replyToken"] == "fixture-reply"
    assert reply["messages"][0]["text"] == "已取消追蹤 6488／上櫃"
