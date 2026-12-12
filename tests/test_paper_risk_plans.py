"""Stop-distance sizing and the PASS/BLOCK gate for simulated entries."""
from datetime import date, datetime, time
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.services.freshness import TAIPEI
from app.trading.paper import (PaperTradeRejected, create_account, execute, execute_plan, plan_trade,
                               risk_rules, snapshot, update_risk_rules)
from app.trading.risk_gate import DayContext, RiskRules, check_entry
from app.trading.sizing import SizingRejected, round_trip_loss, size_long

DAY = date(2026, 12, 14)  # Monday
NOW = datetime(2026, 12, 14, 10, 0, tzinfo=TAIPEI)
LIMITS = dict(cash=Decimal("1000000"), cash_buffer_pct=Decimal("10"),
              max_order_value=Decimal("1000000"), max_position_value=Decimal("1000000"))


@pytest.fixture
def calendar():
    from app.db import put
    put("recommendations:calendar:2026", {"year": 2026, "closed": ["2026-12-25"], "opened": [], "at": 0})


def test_stop_decides_lots_and_fees_count():
    r = size_long("100", "98", "104", trade_date=DAY, max_loss=Decimal("10000"), **LIMITS)
    # 10000 / 2 = 5 lots by price alone; fees and tax push 5 and 4 lots over the limit.
    assert r["shares"] == 3000 and r["lots"] == 3
    assert r["binding_limit"] == "每筆最大虧損"
    four = round_trip_loss(Decimal("100"), Decimal("98"), 4000, asset_type="STOCK", order_mode="REGULAR",
                           trade_date=DAY, fees=("STANDARD", "1", "20"))
    assert four == Decimal("10305")  # 8000 price loss + 570 + 559 commission + 1176 tax
    assert r["max_loss_twd"] == "7729"  # 6000 + 428 + 419 + 882
    assert r["reward_risk"] == "2.00"


def test_day_trade_tax_is_halved_and_odd_lot_sizing():
    regular = round_trip_loss(Decimal("100"), Decimal("98"), 1000, asset_type="STOCK",
                              order_mode="REGULAR", trade_date=DAY, fees=("STANDARD", "1", "20"))
    day = round_trip_loss(Decimal("100"), Decimal("98"), 1000, asset_type="STOCK",
                          order_mode="DAY_TRADE", trade_date=DAY, fees=("STANDARD", "1", "20"))
    assert regular - day == Decimal("147")  # 294 vs 147 tax on 98,000
    odd = size_long("500", "490", "530", trade_date=DAY, order_mode="ODD_LOT",
                    max_loss=Decimal("1000"), **LIMITS)
    assert 0 < odd["shares"] < 100 and odd["lots"] is None


def test_sizing_refuses_bad_plans():
    cases = [("100", "100", "104", "低於進場價"), ("100", "98", "99.5", None),
             ("100", "98", "100", "高於進場價"), ("100.05", "98", "104", "升降單位"),
             ("100", "50", "200", "停損太遠")]
    for entry, stop, target, text in cases:
        if text is None:
            continue
        with pytest.raises(SizingRejected, match=text):
            size_long(entry, stop, target, trade_date=DAY, max_loss=Decimal("10000"), **LIMITS)
    with pytest.raises(SizingRejected, match="零股"):
        size_long("1000", "900", "1300", trade_date=DAY, max_loss=Decimal("50000"), **LIMITS)


def test_cash_buffer_and_position_cap_bind():
    r = size_long("100", "99", "103", trade_date=DAY, max_loss=Decimal("1000000"),
                  cash=Decimal("500000"), cash_buffer_pct=Decimal("10"),
                  max_order_value=Decimal("10000000"), max_position_value=Decimal("10000000"))
    assert r["shares"] == 4000 and r["binding_limit"] == "現金（扣除保留）"
    r = size_long("100", "99", "103", trade_date=DAY, max_loss=Decimal("1000000"),
                  cash=Decimal("10000000"), cash_buffer_pct=Decimal("0"),
                  max_order_value=Decimal("10000000"), max_position_value=Decimal("300000"),
                  position_value=Decimal("100000"))
    assert r["shares"] == 2000 and r["binding_limit"] == "單檔上限"


def _rules(**kw):
    base = dict(max_loss_per_trade=Decimal("10000"), max_daily_loss=Decimal("20000"),
                max_trades_per_day=2, min_reward_risk=Decimal("1.5"), cash_buffer_pct=Decimal("10"))
    return RiskRules(**{**base, **kw})


def _plan(loss="9000", rr="2.00", symbol="2330.TW"):
    return {"symbol": symbol, "entry": "100", "stop": "98", "max_loss_twd": loss, "reward_risk": rr}


def test_gate_pass_and_each_block():
    ok = DayContext(0, Decimal(0), frozenset(), True)
    assert check_entry(_plan(), _rules(), ok, NOW)["verdict"] == "PASS"
    blocks = [
        (_plan(loss="10001"), ok, NOW, "每筆虧損"),
        (_plan(rr="1.20"), ok, NOW, "報酬風險比"),
        (_plan(), DayContext(1, Decimal("12000"), frozenset(), True), NOW, "當日虧損上限"),
        (_plan(), DayContext(2, Decimal(0), frozenset(), True), NOW, "每日筆數"),
        (_plan(), DayContext(1, Decimal(0), frozenset({"2330.TW"}), True), NOW, "重複進場"),
        (_plan(), DayContext(0, Decimal(0), frozenset(), False), NOW, "交易日"),
        (_plan(), DayContext(0, Decimal(0), frozenset(), None), NOW, "交易日曆"),
        (_plan(), ok, NOW.replace(hour=9, minute=0), "進場時段"),
        (_plan(), ok, NOW.replace(hour=13, minute=0), "進場時段"),
    ]
    for plan, ctx, now, text in blocks:
        r = check_entry(plan, _rules(), ctx, now)
        assert r["verdict"] == "BLOCK" and any(text in x for x in r["reasons"]), (text, r["reasons"])


def test_plan_execute_and_daily_limits(calendar):
    create_account("alice")
    assert risk_rules("alice")["max_loss_per_trade"] == "10000.00"
    update_risk_rules("alice", max_trades_per_day=1)
    first = plan_trade("alice", "2330", "100", "98", "104", now=NOW)
    assert first["verdict"] == "PASS" and first["plan"]["shares"] == 1000 and first["plan"]["binding_limit"] == "單筆上限"
    fill = execute_plan("alice", first["plan_id"], now=NOW)
    assert fill["status"] == "FILLED"
    assert execute_plan("alice", first["plan_id"], now=NOW)["duplicate"]
    assert snapshot("alice")["positions"][0]["quantity"] == 1000
    second = plan_trade("alice", "2317", "100", "98", "104", now=NOW)
    assert second["verdict"] == "BLOCK" and second["plan_id"] is None
    assert any("每日筆數" in r for r in second["reasons"])
    # Getting out is never blocked by the day limits.
    assert execute("alice", "exit-1", "2330.TW", "SELL", 1000, "99")["status"] == "FILLED"


def test_plan_expires_and_is_rechecked(calendar):
    create_account("alice")
    a = plan_trade("alice", "2330", "100", "98", "104", now=NOW)
    b = plan_trade("alice", "2317", "100", "98", "104", now=NOW)
    with pytest.raises(PaperTradeRejected, match="過期"):
        execute_plan("alice", a["plan_id"], now=NOW.replace(day=15))
    update_risk_rules("alice", max_loss_per_trade=Decimal("3000"), max_daily_loss=Decimal("4000"))
    execute_plan("alice", a["plan_id"], now=NOW)
    with pytest.raises(PaperTradeRejected, match="當日虧損上限"):
        execute_plan("alice", b["plan_id"], now=NOW)
    with pytest.raises(PaperTradeRejected, match="找不到"):
        create_account("bob"); execute_plan("bob", a["plan_id"], now=NOW)


def test_holiday_and_bad_rules_block(calendar):
    create_account("alice")
    r = plan_trade("alice", "2330", "100", "98", "104", now=NOW.replace(day=25))
    assert r["verdict"] == "BLOCK" and any("休市" in x for x in r["reasons"])
    for bad in ({"max_daily_loss": Decimal("1")}, {"no_entries_before": "14:00"}, {"max_trades_per_day": 0}):
        with pytest.raises(PaperTradeRejected):
            update_risk_rules("alice", **bad)


def test_api_routes_are_private_and_work():
    a = {"Authorization": "Bearer " + "a" * 24}
    with TestClient(app_()) as c:
        assert c.post("/paper/plans", json={}).status_code in (401, 403)
        assert c.get("/paper/risk-rules").status_code in (401, 403)
        assert c.post("/paper/account", headers=a, json={}).status_code == 201
        assert c.put("/paper/risk-rules", headers=a, json={"min_reward_risk": "2"}).json()["min_reward_risk"] == "2.00"
        r = c.post("/paper/plans", headers=a, json={"symbol": "2330", "entry": "100", "stop": "98", "target": "103"})
        assert r.status_code == 200 and r.json()["mode"] == "PAPER" and r.json()["plan_id"] is None
        assert c.post("/paper/plans/999/execute", headers=a).status_code == 400


def app_():
    from app.api.server import app
    return app
