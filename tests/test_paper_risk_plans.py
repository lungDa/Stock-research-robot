"""Stop-distance sizing and the PASS/BLOCK gate for simulated entries."""
from datetime import date, datetime, time
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import Session
from app.services.freshness import TAIPEI
from app.trading.models import PaperOrder, PaperRiskLimit
from app.trading.paper import (PaperTradeRejected, create_account, execute, execute_plan, plan_trade,
                               risk_rules, snapshot, update_fee_settings, update_risk_rules)
from app.trading.risk_gate import DayContext, RiskRules, check_entry, default_rules
from app.trading.sizing import SizingRejected, day_trade_tax, on_tick_grid, round_trip_loss, size_long

DAY = date(2026, 12, 14)  # Monday
NOW = datetime(2026, 12, 14, 10, 0, tzinfo=TAIPEI)
FEES = ("STANDARD", "1", "20")
LIMITS = dict(cash=Decimal("1000000"), cash_buffer_pct=Decimal("10"),
              max_order_value=Decimal("1000000"), max_position_value=Decimal("1000000"))


@pytest.fixture
def calendar():
    from app.db import put
    put("recommendations:calendar:2026", {"year": 2026, "closed": ["2026-12-25"], "opened": [], "at": 0})


def _loss(entry, stop, shares, mode="REGULAR", day=DAY, asset="STOCK"):
    return round_trip_loss(Decimal(entry), Decimal(stop), shares, asset_type=asset, order_mode=mode,
                           trade_date=day, fees=FEES)


def test_stop_decides_lots_and_fees_count():
    r = size_long("100", "98", "104", trade_date=DAY, max_loss=Decimal("10000"), **LIMITS)
    # 10000 / 2 = 5 lots by price alone; fees and tax push 5 and 4 lots over the limit.
    assert r["shares"] == 3000 and r["lots"] == 3 and r["binding_limit"] == "每筆最大虧損"
    assert _loss("100", "98", 4000) == Decimal("10305")  # 8000 + 570 + 559 commission + 1176 tax
    assert r["estimated_stop_loss_twd"] == "7729"  # 6000 + 428 + 419 + 882
    assert r["gross_reward_risk"] == "2.00"
    assert Decimal(r["net_reward_risk"]) < 2 and r["stop_order_active"] is False


def test_net_reward_risk_blocks_a_target_that_loses_after_costs():
    with pytest.raises(SizingRejected, match="仍不賺錢"):
        size_long("100", "99.9", "100.5", trade_date=DAY, max_loss=Decimal("10000"), **LIMITS)


def test_day_trade_tax_window_and_odd_lot_sizing():
    assert _loss("100", "98", 1000) - _loss("100", "98", 1000, "DAY_TRADE") == Decimal("147")
    assert day_trade_tax("98", 1000, date(2027, 12, 31)) == Decimal("147")
    assert day_trade_tax("98", 1000, date(2028, 1, 1)) is None
    later = date(2028, 1, 3)
    assert _loss("100", "98", 1000, "DAY_TRADE", later) == _loss("100", "98", 1000, day=later)
    odd = size_long("500", "490", "530", trade_date=DAY, order_mode="ODD_LOT", max_loss=Decimal("1000"), **LIMITS)
    assert 0 < odd["shares"] < 100 and odd["lots"] is None
    capped = size_long("10", "9.5", "11", trade_date=DAY, order_mode="ODD_LOT", max_loss=Decimal("100000"), **LIMITS)
    assert capped["shares"] == 999 and capped["binding_limit"] == "交易單位上限"


@pytest.mark.parametrize("price,asset,day,ok", [
    ("9.99", "STOCK", DAY, True), ("10.01", "STOCK", DAY, False), ("10.05", "STOCK", DAY, True),
    ("49.95", "STOCK", DAY, True), ("50.05", "STOCK", DAY, False), ("50.1", "STOCK", DAY, True),
    ("999", "STOCK", DAY, True), ("1001", "STOCK", DAY, False), ("1005", "STOCK", DAY, True),
    ("1001", "STOCK", date(2027, 7, 5), True), ("1001", "STOCK", date(2027, 7, 2), False),
    ("49.99", "ETF", DAY, True), ("50", "ETF", DAY, True), ("50.01", "ETF", DAY, False), ("50.05", "ETF", DAY, True),
])
def test_tick_grid_boundaries(price, asset, day, ok):
    assert on_tick_grid(Decimal(price), asset, day) is ok


@pytest.mark.parametrize("entry,stop,target,text", [
    ("100", "100", "104", "低於進場價"), ("100", "98", "100", "高於進場價"),
    ("100.05", "98", "104", "升降單位"), ("100", "50", "200", "停損太遠"),
])
def test_sizing_refuses_bad_plans(entry, stop, target, text):
    with pytest.raises(SizingRejected, match=text):
        size_long(entry, stop, target, trade_date=DAY, max_loss=Decimal("10000"), **LIMITS)


def test_sizing_suggests_odd_lots_and_binds_cash_and_position():
    with pytest.raises(SizingRejected, match="零股"):
        size_long("1000", "900", "1300", trade_date=DAY, max_loss=Decimal("50000"), **LIMITS)
    r = size_long("100", "99", "103", trade_date=DAY, max_loss=Decimal("1000000"), cash=Decimal("500000"),
                  cash_buffer_pct=Decimal("10"), max_order_value=Decimal("10000000"),
                  max_position_value=Decimal("10000000"))
    assert r["shares"] == 4000 and r["binding_limit"] == "現金（扣除保留）"
    r = size_long("100", "99", "103", trade_date=DAY, max_loss=Decimal("1000000"), cash=Decimal("10000000"),
                  cash_buffer_pct=Decimal("0"), max_order_value=Decimal("10000000"),
                  max_position_value=Decimal("300000"), position_value=Decimal("100000"))
    assert r["shares"] == 2000 and r["binding_limit"] == "單檔上限"


def _rules(**kw):
    base = dict(max_loss_per_trade=Decimal("10000"), max_daily_loss=Decimal("20000"),
                max_trades_per_day=2, min_reward_risk=Decimal("1.5"), cash_buffer_pct=Decimal("10"))
    return RiskRules(**{**base, **kw})


def _plan(loss="9000", rr="2.0", symbol="2330.TW"):
    return {"symbol": symbol, "entry": "100", "stop": "98", "estimated_stop_loss_twd": loss, "net_reward_risk": rr}


def test_gate_pass_and_each_block():
    ok = DayContext(0, Decimal(0), frozenset(), True)
    assert check_entry(_plan(), _rules(), ok, NOW)["verdict"] == "PASS"
    wide = _rules(no_entries_before=time(0, 0), no_entries_after=time(23, 59))
    blocks = [
        (_plan(loss="10001"), _rules(), ok, NOW, "每筆虧損"),
        (_plan(rr="1.49"), _rules(), ok, NOW, "報酬風險比"),
        (_plan(), _rules(), DayContext(1, Decimal("12000"), frozenset(), True), NOW, "當日虧損上限"),
        (_plan(), _rules(), DayContext(2, Decimal(0), frozenset(), True), NOW, "每日筆數"),
        (_plan(), _rules(), DayContext(1, Decimal(0), frozenset({"2330.TW"}), True), NOW, "重複進場"),
        (_plan(symbol="2330.TWO"), _rules(), DayContext(1, Decimal(0), frozenset({"2330.TW"}), True), NOW, "重複進場"),
        (_plan(), _rules(), DayContext(0, Decimal(0), frozenset(), False), NOW, "休市"),
        (_plan(), _rules(), DayContext(0, Decimal(0), frozenset(), None), NOW, "交易日曆"),
        (_plan(), _rules(), ok, NOW.replace(hour=9, minute=4, second=59), "進場時段"),
        (_plan(), _rules(), ok, NOW.replace(hour=13, minute=0), "進場時段"),
        (_plan(), wide, ok, NOW.replace(hour=20), "進場時段"),  # never outside the exchange session
    ]
    for plan, rules, ctx, now, text in blocks:
        r = check_entry(plan, rules, ctx, now)
        assert r["verdict"] == "BLOCK" and any(text in x for x in r["reasons"]), (text, r["reasons"])
    assert check_entry(_plan(), _rules(), ok, NOW.replace(hour=9, minute=5))["verdict"] == "PASS"
    assert check_entry(_plan(), _rules(), ok, NOW.replace(hour=12, minute=59, second=59))["verdict"] == "PASS"


def test_defaults_survive_tiny_accounts():
    rules = default_rules("10")
    assert rules.max_loss_per_trade == 1 and rules.max_daily_loss >= rules.max_loss_per_trade


def test_direct_buy_needs_a_plan_but_sells_never_do(calendar):
    create_account("alice")
    with pytest.raises(PaperTradeRejected, match="試算"):
        execute("alice", "x", "2330.TW", "BUY", 1000, "100")
    first = plan_trade("alice", "2330", "100", "98", "104", now=NOW)
    assert first["verdict"] == "PASS" and first["plan"]["binding_limit"] == "單筆上限"
    execute_plan("alice", first["plan_id"], now=NOW)
    assert execute("alice", "exit-1", "2330.TW", "SELL", 1000, "99", now=NOW)["status"] == "FILLED"


def test_plan_execute_daily_limits_and_idempotency(calendar):
    create_account("alice")
    update_risk_rules("alice", max_trades_per_day=1)
    first = plan_trade("alice", "2330", "100", "98", "104", now=NOW)
    assert first["plan"]["shares"] == 1000
    fill = execute_plan("alice", first["plan_id"], now=NOW)
    assert fill["status"] == "FILLED"
    again = execute_plan("alice", first["plan_id"], now=NOW)
    assert again["duplicate"] and again["order_id"] == fill["order_id"]
    assert snapshot("alice")["positions"][0]["quantity"] == 1000
    second = plan_trade("alice", "2317", "100", "98", "104", now=NOW)
    assert second["verdict"] == "BLOCK" and second["plan_id"] is None
    assert any("每日筆數" in r for r in second["reasons"])


def test_reserved_plan_order_id_cannot_be_claimed():
    create_account("alice")
    update_risk_rules("alice", require_plan_for_buy=False)
    with pytest.raises(PaperTradeRejected, match="識別碼"):
        execute("alice", "plan:1", "2330.TW", "BUY", 1000, "100")


def test_plan_expires_and_is_rechecked_with_current_settings(calendar):
    create_account("alice")
    a = plan_trade("alice", "2330", "100", "98", "104", now=NOW)
    b = plan_trade("alice", "2317", "100", "98", "104", now=NOW)
    c = plan_trade("alice", "2303", "100", "98", "104", now=NOW)
    with pytest.raises(PaperTradeRejected, match="過期"):
        execute_plan("alice", a["plan_id"], now=NOW.replace(day=15))
    update_risk_rules("alice", max_loss_per_trade=Decimal("3000"), max_daily_loss=Decimal("4000"))
    execute_plan("alice", a["plan_id"], now=NOW)
    with pytest.raises(PaperTradeRejected, match="剩餘風險額度|當日虧損上限"):
        execute_plan("alice", b["plan_id"], now=NOW)
    update_risk_rules("alice", max_daily_loss=Decimal("100000"), max_loss_per_trade=Decimal("100000"),
                      cash_buffer_pct=Decimal("99.9"))
    with pytest.raises(PaperTradeRejected, match="現金保留"):
        execute_plan("alice", c["plan_id"], now=NOW)
    create_account("bob")
    with pytest.raises(PaperTradeRejected, match="找不到"):
        execute_plan("bob", a["plan_id"], now=NOW)


def test_higher_fees_after_planning_are_rechecked(calendar):
    create_account("alice")
    p = plan_trade("alice", "2330", "100", "98", "104", order_mode="ODD_LOT", now=NOW)
    assert p["verdict"] == "PASS"
    update_fee_settings("alice", "CUSTOM", "1", "2000")
    with pytest.raises(PaperTradeRejected, match="風控阻擋"):
        execute_plan("alice", p["plan_id"], now=NOW)


def test_remaining_daily_budget_sizes_smaller(calendar):
    create_account("alice")
    update_risk_rules("alice", max_daily_loss=Decimal("12000"))
    with Session.begin() as s:
        limits = s.get(PaperRiskLimit, 1)
        limits.max_order_value = limits.max_position_value = Decimal("1000000")
    first = plan_trade("alice", "2330", "100", "98", "104", now=NOW)
    assert first["plan"]["shares"] == 3000
    execute_plan("alice", first["plan_id"], now=NOW)
    second = plan_trade("alice", "2317", "100", "98", "104", now=NOW)
    assert second["verdict"] == "PASS" and second["plan"]["shares"] == 1000  # 4,271 left today


def test_day_trade_sell_pays_reduced_tax_only_when_paired(calendar):
    create_account("alice")
    p = plan_trade("alice", "2330", "100", "98", "104", order_mode="DAY_TRADE", now=NOW)
    execute_plan("alice", p["plan_id"], now=NOW)
    sell = execute("alice", "dt-exit", "2330.TW", "SELL", 1000, "98", order_mode="DAY_TRADE", now=NOW)
    assert sell["transaction_tax"] == "147"
    update_risk_rules("alice", require_plan_for_buy=False)
    execute("alice", "carry", "2317.TW", "BUY", 1000, "100", now=NOW)
    with Session.begin() as s:  # pretend the buy happened on an earlier day
        order = s.scalar(select(PaperOrder).where(PaperOrder.client_order_id == "carry"))
        order.created_at = datetime(2026, 12, 11, 10, tzinfo=TAIPEI)
    nextday = execute("alice", "carry-exit", "2317.TW", "SELL", 1000, "98", order_mode="DAY_TRADE", now=NOW)
    assert nextday["transaction_tax"] == "294"


def test_asset_type_must_match_code_and_holiday_and_bad_rules_block(calendar):
    create_account("alice")
    with pytest.raises(PaperTradeRejected, match="商品類別"):
        plan_trade("alice", "2330", "100", "98", "104", asset_type="ETF", now=NOW)
    r = plan_trade("alice", "2330", "100", "98", "104", now=NOW.replace(day=25))
    assert r["verdict"] == "BLOCK" and any("休市" in x for x in r["reasons"])
    for bad in ({"max_daily_loss": Decimal("1")}, {"no_entries_before": "14:00"}, {"max_trades_per_day": 0},
                {"no_entries_before": "00:00"}, {"cash_buffer_pct": Decimal("99.999")},
                {"min_reward_risk": Decimal("0.001")}):
        with pytest.raises(PaperTradeRejected):
            update_risk_rules("alice", **bad)
    assert risk_rules("alice")["max_loss_per_trade"] == "10000.00"


def test_api_end_to_end(calendar, monkeypatch):
    from app.services import freshness
    monkeypatch.setattr(freshness, "local_now", lambda: NOW)
    a = {"Authorization": "Bearer " + "a" * 24}
    with TestClient(app_()) as c:
        assert c.post("/paper/plans", json={}).status_code in (401, 403)
        assert c.get("/paper/risk-rules").status_code in (401, 403)
        assert c.post("/paper/account", headers=a, json={}).status_code == 201
        assert c.put("/paper/risk-rules", headers=a, json={"min_reward_risk": "1.2"}).json()["min_reward_risk"] == "1.20"
        assert c.put("/paper/risk-rules", headers=a, json={"cash_buffer_pct": "99.999"}).status_code == 422
        r = c.post("/paper/plans", headers=a, json={"symbol": "2330", "entry": "100", "stop": "98", "target": "104"})
        body = r.json()
        assert r.status_code == 200 and body["verdict"] == "PASS" and body["mode"] == "PAPER", body
        fill = c.post(f"/paper/plans/{body['plan_id']}/execute", headers=a)
        assert fill.status_code == 200 and fill.json()["status"] == "FILLED"
        assert c.post("/paper/plans/999/execute", headers=a).status_code == 400


def app_():
    from app.api.server import app
    return app


def test_realised_gap_loss_uses_more_of_the_day_than_planned(calendar):
    create_account("alice")
    update_risk_rules("alice", max_loss_per_trade=Decimal("3000"), max_daily_loss=Decimal("6000"))
    p = plan_trade("alice", "2330", "100", "98", "104", now=NOW)
    execute_plan("alice", p["plan_id"], now=NOW)
    # Gap far through the stop: sell 1000 at 94 => about -6,400 after costs.
    execute("alice", "gap-exit", "2330.TW", "SELL", 1000, "94", now=NOW)
    nxt = plan_trade("alice", "2317", "100", "98", "104", now=NOW)
    assert nxt["verdict"] == "BLOCK" and any("剩餘風險額度" in r or "當日虧損上限" in r for r in nxt["reasons"])


def test_direct_buys_count_as_entries_when_the_gate_is_back_on(calendar):
    create_account("alice")
    update_risk_rules("alice", require_plan_for_buy=False, max_trades_per_day=1)
    execute("alice", "direct", "2330.TW", "BUY", 1000, "100", now=NOW)
    update_risk_rules("alice", require_plan_for_buy=True)
    r = plan_trade("alice", "2330", "100", "98", "104", now=NOW)
    assert r["verdict"] == "BLOCK" and any("每日筆數" in x for x in r["reasons"])
    assert any("重複進場" in x for x in r["reasons"])


def test_odd_lot_buys_are_not_paired_for_day_trade_tax(calendar):
    create_account("alice")
    update_risk_rules("alice", require_plan_for_buy=False)
    execute("alice", "odd", "2330.TW", "BUY", 999, "100", order_mode="ODD_LOT", now=NOW)
    execute("alice", "odd2", "2330.TW", "BUY", 1, "100", order_mode="ODD_LOT", now=NOW)
    sell = execute("alice", "dt", "2330.TW", "SELL", 1000, "100", order_mode="DAY_TRADE", now=NOW)
    assert sell["transaction_tax"] == "300"  # full rate: nothing bought as DAY_TRADE today
