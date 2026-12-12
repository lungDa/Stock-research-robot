"""Deterministic paper fills. Caller-supplied prices are *not* real market executions."""
import re
from decimal import Decimal, InvalidOperation
from sqlalchemy import select
from app.db import Session
from app.trading.fees import PaperFeeSetting, fee_breakdown
from app.trading.tw_rules import validate_order_mode
from app.trading.models import (PaperAccount, PaperOrder, PaperExecution,
                                PaperPosition, PaperRiskLimit, PaperAllocation, PaperOrderDetail,
                                PaperRiskRule, PaperTradePlan)

class PaperTradeRejected(ValueError): pass


def normalize_symbol(symbol):
    if not isinstance(symbol, str):
        raise PaperTradeRejected("股票代號格式錯誤")
    symbol = symbol.strip().upper()
    if not re.fullmatch(r"[0-9]{4,6}(?:[.](?:TW|TWO))?", symbol):
        raise PaperTradeRejected("股票代號格式錯誤")
    return symbol if "." in symbol else symbol + ".TW"


def _fee_result(detail):
    return {key: str(getattr(detail, key)) for key in
            ("broker_fee", "transaction_tax", "net_cash")}

def amount(value):
    try:
        d = Decimal(str(value))
        if not d.is_finite() or d <= 0 or d.as_tuple().exponent < -4:
            raise PaperTradeRejected("價格必須為正且最多四位小數")
        return d
    except (InvalidOperation, TypeError):
        raise PaperTradeRejected("無效價格")

def create_account(user, starting_cash="1000000"):
    if not isinstance(user, str) or not user or len(user) > 100:
        raise PaperTradeRejected("使用者無效")
    cash = amount(starting_cash)
    with Session.begin() as s:
        if s.scalar(select(PaperAccount).where(PaperAccount.user == user)):
            raise PaperTradeRejected("模擬帳戶已存在")
        a = PaperAccount(user=user, initial_cash=cash, cash=cash)
        s.add(a); s.flush()
        s.add(PaperFeeSetting(account_id=a.id, mode='STANDARD', discount=Decimal('1'), minimum_fee=Decimal('20')))
        s.add(PaperRiskLimit(account_id=a.id, max_order_value=min(cash, Decimal("100000")),
                             max_position_value=min(cash, Decimal("200000"))))
        for name, pct in (("swing", "50"), ("intraday", "30"), ("reserve", "20")):
            s.add(PaperAllocation(account_id=a.id, strategy=name, percentage=Decimal(pct)))
        return a.id

def execute(user, client_order_id, symbol, side, quantity, price, asset_type='STOCK', order_mode='REGULAR'):
    """Immediately settle one simulated fill, atomically and idempotently.

    SQLite serializes writes; PostgreSQL row lock protects account cash/positions.
    Fees are simulated; no market feed, broker, slippage or actual settlement.
    """
    if not isinstance(client_order_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", client_order_id):
        raise PaperTradeRejected("委託識別碼無效")
    symbol = normalize_symbol(symbol)
    if side not in ("BUY", "SELL") or type(quantity) is not int or not 1 <= quantity <= 1000000:
        raise PaperTradeRejected("買賣方向或股數無效")
    px = amount(price)
    try: validate_order_mode(order_mode, quantity, asset_type)
    except ValueError as exc: raise PaperTradeRejected(str(exc)) from exc
    if asset_type not in ('STOCK','ETF'): raise PaperTradeRejected('商品類別無效')
    with Session.begin() as s:
        a = s.scalar(select(PaperAccount).where(PaperAccount.user == user).with_for_update())
        if not a: raise PaperTradeRejected("模擬帳戶不存在")
        previous = s.scalar(select(PaperOrder).where(PaperOrder.account_id == a.id,
                              PaperOrder.client_order_id == client_order_id))
        if previous:
            if (normalize_symbol(previous.symbol), previous.side, previous.quantity, previous.price) != (symbol, side, quantity, px):
                raise PaperTradeRejected("重複委託識別碼內容不一致")
            detail = s.get(PaperOrderDetail, previous.id)
            if detail and (detail.asset_type, detail.order_mode) != (asset_type, order_mode):
                raise PaperTradeRejected("重複委託識別碼的商品類別或交易方式不一致")
            return {"order_id": previous.id, "status": previous.status, "duplicate": True,
                    "legacy_details_unavailable": detail is None,
                    **(_fee_result(detail) if detail else {})}
        if a.halted: raise PaperTradeRejected("模擬交易已緊急停止")
        limits = s.get(PaperRiskLimit, a.id)
        fee_config = s.get(PaperFeeSetting, a.id)
        if not fee_config: raise PaperTradeRejected('模擬費率設定不存在')
        try:
            fees = fee_breakdown(px, quantity, side, asset_type, fee_config.mode, fee_config.discount, fee_config.minimum_fee)
        except ValueError as exc: raise PaperTradeRejected(str(exc)) from exc
        value = px * quantity
        if not limits or value > limits.max_order_value: raise PaperTradeRejected("超過單筆交易上限")
        p = s.scalar(select(PaperPosition).where(PaperPosition.account_id == a.id,
                     PaperPosition.symbol == symbol).with_for_update())
        # Earlier releases accepted bare codes as distinct positions. Consolidate
        # aliases under the account lock, inside this order's transaction only.
        if symbol.endswith('.TW'):
            legacy = s.scalar(select(PaperPosition).where(PaperPosition.account_id == a.id,
                              PaperPosition.symbol == symbol[:-3]).with_for_update())
            if legacy:
                if p:
                    p.quantity += legacy.quantity
                    p.cost_basis += legacy.cost_basis
                    s.delete(legacy)
                else:
                    legacy.symbol = symbol
                    p = legacy
        if side == "BUY":
            if -fees['net_cash'] > a.cash: raise PaperTradeRejected("模擬可用現金不足")
            old_qty = p.quantity if p else 0
            if (old_qty + quantity) * px > limits.max_position_value:
                raise PaperTradeRejected("超過單檔持倉上限")
            a.cash += fees['net_cash']
            if not p:
                p = PaperPosition(account_id=a.id, symbol=symbol, quantity=0, cost_basis=Decimal(0))
                s.add(p)
            p.cost_basis += value + fees['broker_fee']; p.quantity += quantity
        else:
            if not p or p.quantity < quantity: raise PaperTradeRejected("模擬庫存不足")
            average = p.cost_basis / p.quantity
            p.quantity -= quantity
            p.cost_basis = Decimal(0) if p.quantity == 0 else p.cost_basis - average * quantity
            a.cash += fees['net_cash']
        order = PaperOrder(account_id=a.id, client_order_id=client_order_id,
                           symbol=symbol, side=side, quantity=quantity, price=px, status="FILLED")
        s.add(order); s.flush()
        s.add(PaperExecution(order_id=order.id, quantity=quantity, price=px))
        s.add(PaperOrderDetail(order_id=order.id, asset_type=asset_type, order_mode=order_mode,
                              **{key: fees[key] for key in ('broker_fee','transaction_tax','net_cash')}))
        return {"order_id": order.id, "status": "FILLED", "duplicate": False, "broker_fee":str(fees['broker_fee']),"transaction_tax":str(fees['transaction_tax']),"net_cash":str(fees['net_cash'])}

def snapshot(user):
    with Session() as s:
        a = s.scalar(select(PaperAccount).where(PaperAccount.user == user))
        if not a: raise PaperTradeRejected("模擬帳戶不存在")
        positions = s.scalars(select(PaperPosition).where(PaperPosition.account_id == a.id)).all()
        config=s.get(PaperFeeSetting,a.id)
        limits=s.get(PaperRiskLimit,a.id)
        orders=s.execute(select(PaperOrder, PaperOrderDetail).outerjoin(PaperOrderDetail,
            PaperOrderDetail.order_id==PaperOrder.id).where(PaperOrder.account_id==a.id)
            .order_by(PaperOrder.id.desc()).limit(30)).all()
        return {"cash": str(a.cash), "initial_cash": str(a.initial_cash), "halted": a.halted,
                "risk_limits": {"max_order_value":str(limits.max_order_value),
                                "max_position_value":str(limits.max_position_value)} if limits else None,
                "recent_orders": [{"order_id":o.id,"symbol":o.symbol,"side":o.side,
                    "quantity":o.quantity,"price":str(o.price),"created_at":o.created_at.isoformat(),
                    "asset_type":d.asset_type if d else None,"order_mode":d.order_mode if d else None,
                    "legacy_details_unavailable":d is None,**(_fee_result(d) if d else {})} for o,d in orders],
                "fee_settings": {"mode":config.mode,"discount":str(config.discount),"minimum_fee":str(config.minimum_fee)} if config else None,
                "positions": [{"symbol": p.symbol, "quantity": p.quantity,
                               "cost_basis": str(p.cost_basis)} for p in positions]}

def halt(user):
    with Session.begin() as s:
        a = s.scalar(select(PaperAccount).where(PaperAccount.user == user).with_for_update())
        if not a: raise PaperTradeRejected("模擬帳戶不存在")
        a.halted = True

def update_fee_settings(user, mode, discount, minimum_fee):
    """Update one account's simulation commission policy only."""
    try:
        fee_breakdown(Decimal("100"), 1, "BUY", "STOCK", mode, discount, minimum_fee)
    except (ValueError, ArithmeticError) as exc: raise PaperTradeRejected(str(exc)) from exc
    with Session.begin() as s:
        a=s.scalar(select(PaperAccount).where(PaperAccount.user==user).with_for_update())
        if not a: raise PaperTradeRejected("模擬帳戶不存在")
        cfg=s.get(PaperFeeSetting,a.id)
        if not cfg: raise PaperTradeRejected("模擬費率設定不存在")
        cfg.mode=mode;cfg.discount=Decimal(str(discount));cfg.minimum_fee=Decimal(str(minimum_fee))
    return {"mode":mode,"discount":str(discount),"minimum_fee":str(minimum_fee)}


# --- Day-trade risk rules, sizing and plans (adapted from day-trader-skill, MIT) ---

def _rules_row(s, a):
    from app.trading.risk_gate import default_rules
    row = s.get(PaperRiskRule, a.id)
    if row is None:
        d = default_rules(a.initial_cash)
        row = PaperRiskRule(account_id=a.id, max_loss_per_trade=d.max_loss_per_trade,
                            max_daily_loss=d.max_daily_loss, max_trades_per_day=d.max_trades_per_day,
                            min_reward_risk=d.min_reward_risk, cash_buffer_pct=d.cash_buffer_pct,
                            no_entries_before="09:05", no_entries_after="13:00")
        s.add(row); s.flush()
    return row


def _rules(row):
    from app.trading.risk_gate import RiskRules, parse_hhmm
    return RiskRules(max_loss_per_trade=Decimal(row.max_loss_per_trade),
                     max_daily_loss=Decimal(row.max_daily_loss),
                     max_trades_per_day=row.max_trades_per_day,
                     min_reward_risk=Decimal(row.min_reward_risk),
                     cash_buffer_pct=Decimal(row.cash_buffer_pct),
                     no_entries_before=parse_hhmm(row.no_entries_before),
                     no_entries_after=parse_hhmm(row.no_entries_after))


def _cents(value):
    return format(Decimal(value).quantize(Decimal("0.01")), "f")


def _rules_dict(row):
    return {"max_loss_per_trade": _cents(row.max_loss_per_trade), "max_daily_loss": _cents(row.max_daily_loss),
            "max_trades_per_day": row.max_trades_per_day, "min_reward_risk": _cents(row.min_reward_risk),
            "cash_buffer_pct": _cents(row.cash_buffer_pct), "no_entries_before": row.no_entries_before,
            "no_entries_after": row.no_entries_after}


def _account(s, user, lock=False):
    q = select(PaperAccount).where(PaperAccount.user == user)
    a = s.scalar(q.with_for_update() if lock else q)
    if not a: raise PaperTradeRejected("模擬帳戶不存在")
    return a


def risk_rules(user):
    with Session.begin() as s:
        return _rules_dict(_rules_row(s, _account(s, user)))


def update_risk_rules(user, **changes):
    from app.trading.risk_gate import parse_hhmm
    allowed = {"max_loss_per_trade", "max_daily_loss", "max_trades_per_day", "min_reward_risk",
               "cash_buffer_pct", "no_entries_before", "no_entries_after"}
    if set(changes) - allowed: raise PaperTradeRejected("不支援的風控欄位")
    with Session.begin() as s:
        row = _rules_row(s, _account(s, user, lock=True))
        values = {**_rules_dict(row), **{k: v for k, v in changes.items() if v is not None}}
        try:
            money = {k: Decimal(str(values[k])) for k in ("max_loss_per_trade", "max_daily_loss",
                                                          "min_reward_risk", "cash_buffer_pct")}
            trades = values["max_trades_per_day"]
            before, after = parse_hhmm(values["no_entries_before"]), parse_hhmm(values["no_entries_after"])
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise PaperTradeRejected(f"風控設定無效：{exc}") from exc
        if (any(not v.is_finite() for v in money.values()) or money["max_loss_per_trade"] <= 0
                or money["max_daily_loss"] < money["max_loss_per_trade"] or money["min_reward_risk"] < 0
                or not 0 <= money["cash_buffer_pct"] < 100 or type(trades) is not int or not 1 <= trades <= 50
                or not before < after):
            raise PaperTradeRejected("風控設定無效：每日虧損上限須不小於每筆上限，筆數1至50，時段開始須早於結束")
        for k, v in money.items(): setattr(row, k, v)
        row.max_trades_per_day = trades
        row.no_entries_before, row.no_entries_after = values["no_entries_before"], values["no_entries_after"]
        return _rules_dict(row)


def _day_context(s, a, day, read=None):
    from app.trading.risk_gate import DayContext
    from app.services.trading_calendar import cached_read, session
    done = s.scalars(select(PaperTradePlan).where(PaperTradePlan.account_id == a.id,
                     PaperTradePlan.trade_date == day, PaperTradePlan.status == "EXECUTED")).all()
    return DayContext(trades_today=len(done), risk_used_today=sum((p.max_loss for p in done), Decimal(0)),
                      symbols_today=frozenset(p.symbol for p in done),
                      session_open=session(day, read or cached_read))


def _now(now):
    from app.services.freshness import local_now
    return now or local_now()


def plan_trade(user, symbol, entry, stop, target, asset_type="STOCK", order_mode="REGULAR", now=None):
    """Size a long entry from its stop and run the risk gate. Stores the plan only on PASS."""
    from app.services.freshness import TAIPEI
    from app.trading.risk_gate import check_entry
    from app.trading.sizing import SizingRejected, size_long
    symbol = normalize_symbol(symbol)
    now = _now(now)
    day = now.astimezone(TAIPEI).date()
    with Session.begin() as s:
        a = _account(s, user, lock=True)
        if a.halted: raise PaperTradeRejected("模擬交易已緊急停止")
        row = _rules_row(s, a)
        rules = _rules(row)
        limits = s.get(PaperRiskLimit, a.id)
        cfg = s.get(PaperFeeSetting, a.id)
        if not limits or not cfg: raise PaperTradeRejected("模擬帳戶設定不完整")
        held = s.scalar(select(PaperPosition).where(PaperPosition.account_id == a.id,
                        PaperPosition.symbol == symbol))
        try:
            sized = size_long(entry, stop, target, trade_date=day, asset_type=asset_type, order_mode=order_mode,
                              max_loss=rules.max_loss_per_trade, cash=a.cash,
                              cash_buffer_pct=rules.cash_buffer_pct, max_order_value=limits.max_order_value,
                              max_position_value=limits.max_position_value,
                              position_value=(held.quantity if held else 0) * Decimal(str(entry)),
                              fees=(cfg.mode, cfg.discount, cfg.minimum_fee))
        except (SizingRejected, InvalidOperation, ValueError) as exc:
            return {"verdict": "BLOCK", "reasons": [f"張數試算：{exc}"], "checks": [], "plan": None,
                    "rules": _rules_dict(row)}
        sized["symbol"] = symbol
        result = check_entry(sized, rules, _day_context(s, a, day), now)
        plan_id = None
        if result["verdict"] == "PASS":
            p = PaperTradePlan(account_id=a.id, trade_date=day, symbol=symbol, asset_type=asset_type,
                               order_mode=order_mode, entry=Decimal(sized["entry"]), stop=Decimal(sized["stop"]),
                               target=Decimal(sized["target"]), quantity=sized["shares"],
                               max_loss=Decimal(sized["max_loss_twd"]), status="PLANNED")
            s.add(p); s.flush(); plan_id = p.id
        return {**result, "plan_id": plan_id, "plan": sized, "rules": _rules_dict(row)}


def execute_plan(user, plan_id, now=None):
    """Fill a stored PASS plan at its entry price after re-checking today's limits."""
    from app.services.freshness import TAIPEI
    from app.trading.risk_gate import check_entry
    now = _now(now)
    day = now.astimezone(TAIPEI).date()
    with Session.begin() as s:
        a = _account(s, user, lock=True)
        p = s.get(PaperTradePlan, plan_id) if type(plan_id) is int else None
        if not p or p.account_id != a.id: raise PaperTradeRejected("找不到這筆計畫")
        if p.status == "EXECUTED":
            return {"order_id": p.order_id, "status": "FILLED", "duplicate": True, "plan_id": p.id}
        if p.trade_date != day: raise PaperTradeRejected("計畫已過期，請重新試算")
        rules = _rules(_rules_row(s, a))
        plan = {"symbol": p.symbol, "entry": str(p.entry), "stop": str(p.stop),
                "max_loss_twd": str(p.max_loss),
                "reward_risk": str(((p.target - p.entry) / (p.entry - p.stop)).quantize(Decimal("0.01"), rounding="ROUND_FLOOR"))}
        verdict = check_entry(plan, rules, _day_context(s, a, day), now)
        if verdict["verdict"] != "PASS":
            raise PaperTradeRejected("風控阻擋：" + "；".join(verdict["reasons"]))
        args = (p.symbol, p.quantity, p.entry, p.asset_type, p.order_mode)
    symbol, quantity, entry, asset_type, order_mode = args
    fill = execute(user, f"plan-{plan_id}", symbol, "BUY", quantity, entry, asset_type, order_mode)
    with Session.begin() as s:
        p = s.get(PaperTradePlan, plan_id)
        p.status, p.order_id = "EXECUTED", fill["order_id"]
    return {**fill, "plan_id": plan_id}
