"""Deterministic paper fills. Caller-supplied prices are *not* real market executions."""
import re
from decimal import Decimal, InvalidOperation
from sqlalchemy import select
from app.db import Session
from app.trading.fees import PaperFeeSetting, fee_breakdown
from app.trading.tw_rules import validate_order_mode
from app.trading.models import (PaperAccount, PaperOrder, PaperExecution,
                                PaperPosition, PaperRiskLimit, PaperAllocation, PaperOrderDetail,
                                PaperRiskRule, PaperTradePlan, PaperRealizedPnl)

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
        s.add(_new_rules_row(a))
        for name, pct in (("swing", "50"), ("intraday", "30"), ("reserve", "20")):
            s.add(PaperAllocation(account_id=a.id, strategy=name, percentage=Decimal(pct)))
        return a.id

def _day_bounds(day):
    from datetime import datetime, time, timedelta, timezone
    from app.services.freshness import TAIPEI
    start = datetime.combine(day, time(0), TAIPEI).astimezone(timezone.utc)
    return start, start + timedelta(days=1)


def _same_day_buy_left(s, account_id, symbol, day):
    """DAY_TRADE shares bought today and not yet sold as DAY_TRADE today.

    Odd-lot, after-hours and regular buys are not paired, so the reduced tax
    only applies to same-day round trips marked as day trades.
    """
    start, end = _day_bounds(day)
    rows = s.execute(select(PaperOrder.side, PaperOrder.quantity)
                     .join(PaperOrderDetail, PaperOrderDetail.order_id == PaperOrder.id)
                     .where(PaperOrder.account_id == account_id, PaperOrder.symbol == symbol,
                            PaperOrderDetail.order_mode == "DAY_TRADE",
                            PaperOrder.created_at >= start, PaperOrder.created_at < end)).all()
    bought = sum(q for side, q in rows if side == "BUY")
    sold = sum(q for side, q in rows if side == "SELL")
    return max(0, bought - sold)


def _fees(s, a, fee_config, px, quantity, side, asset_type, order_mode, symbol, now):
    """Commission and tax; a DAY_TRADE sell of shares bought the same day gets the reduced stock tax."""
    from app.services.freshness import TAIPEI
    from app.trading.sizing import day_trade_tax
    fees = fee_breakdown(px, quantity, side, asset_type, fee_config.mode, fee_config.discount, fee_config.minimum_fee)
    if side == "SELL" and order_mode == "DAY_TRADE" and asset_type == "STOCK":
        day = now.astimezone(TAIPEI).date()
        paired = min(quantity, _same_day_buy_left(s, a.id, symbol, day))
        reduced = day_trade_tax(px, paired, day)
        if paired and reduced is not None:
            normal_part = (px * (quantity - paired) * Decimal("0.003")).quantize(Decimal("1"), rounding="ROUND_HALF_UP")
            tax = reduced + normal_part
            fees = {**fees, "transaction_tax": tax, "net_cash": fees["gross"] - fees["broker_fee"] - tax}
    return fees


def _fill(s, a, client_order_id, symbol, side, quantity, px, asset_type, order_mode, now):
    """Settle one simulated fill inside the caller's transaction (account already locked)."""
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
        fees = _fees(s, a, fee_config, px, quantity, side, asset_type, order_mode, symbol, now)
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
        realized = fees['net_cash'] - average * quantity
        p.quantity -= quantity
        p.cost_basis = Decimal(0) if p.quantity == 0 else p.cost_basis - average * quantity
        a.cash += fees['net_cash']
    from datetime import timezone
    order = PaperOrder(account_id=a.id, client_order_id=client_order_id, created_at=now.astimezone(timezone.utc),
                       symbol=symbol, side=side, quantity=quantity, price=px, status="FILLED")
    s.add(order); s.flush()
    s.add(PaperExecution(order_id=order.id, quantity=quantity, price=px))
    s.add(PaperOrderDetail(order_id=order.id, asset_type=asset_type, order_mode=order_mode,
                          **{key: fees[key] for key in ('broker_fee','transaction_tax','net_cash')}))
    if side == "SELL":
        from app.services.freshness import TAIPEI
        s.add(PaperRealizedPnl(order_id=order.id, account_id=a.id, symbol=symbol,
                               trade_date=now.astimezone(TAIPEI).date(), realized=realized.quantize(Decimal("0.0001"))))
    return {"order_id": order.id, "status": "FILLED", "duplicate": False, "broker_fee":str(fees['broker_fee']),"transaction_tax":str(fees['transaction_tax']),"net_cash":str(fees['net_cash'])}


def _validate_order(symbol, side, quantity, price, asset_type, order_mode):
    symbol = normalize_symbol(symbol)
    if side not in ("BUY", "SELL") or type(quantity) is not int or not 1 <= quantity <= 1000000:
        raise PaperTradeRejected("買賣方向或股數無效")
    px = amount(price)
    try: validate_order_mode(order_mode, quantity, asset_type)
    except ValueError as exc: raise PaperTradeRejected(str(exc)) from exc
    if asset_type not in ('STOCK','ETF'): raise PaperTradeRejected('商品類別無效')
    check_asset_type(symbol, asset_type)
    return symbol, px


def execute(user, client_order_id, symbol, side, quantity, price, asset_type='STOCK', order_mode='REGULAR', now=None):
    """Immediately settle one simulated fill, atomically and idempotently.

    While the account's risk rules require a plan, a BUY must go through
    plan_trade() and execute_plan(); sells (getting out) are always allowed.
    SQLite serializes writes; PostgreSQL row lock protects account cash/positions.
    Fees are simulated; no market feed, broker, slippage or actual settlement.
    """
    if not isinstance(client_order_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", client_order_id):
        raise PaperTradeRejected("委託識別碼無效")
    symbol, px = _validate_order(symbol, side, quantity, price, asset_type, order_mode)
    with Session.begin() as s:
        a = _account(s, user, lock=True)
        if side == "BUY":
            existing = s.scalar(select(PaperOrder).where(PaperOrder.account_id == a.id,
                                PaperOrder.client_order_id == client_order_id))
            if existing is None and _rules_row(s, a).require_plan_for_buy:
                raise PaperTradeRejected("買進須先用「試算」建立通過風控的計畫；可在風控設定關閉此要求")
        return _fill(s, a, client_order_id, symbol, side, quantity, px, asset_type, order_mode, _now(now))


def check_asset_type(symbol, asset_type):
    """Taiwan ETF codes start with 00; reject a stock filed as an ETF or the reverse."""
    is_etf = symbol.split(".")[0].startswith("00")
    if is_etf != (asset_type == "ETF"):
        raise PaperTradeRejected("商品類別與代號不符（ETF 代號以 00 開頭）")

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

RULE_FIELDS = ("max_loss_per_trade", "max_daily_loss", "max_trades_per_day", "min_reward_risk",
               "cash_buffer_pct", "no_entries_before", "no_entries_after", "require_plan_for_buy")


def _new_rules_row(a):
    from app.trading.risk_gate import default_rules
    d = default_rules(a.initial_cash)
    return PaperRiskRule(account_id=a.id, max_loss_per_trade=d.max_loss_per_trade,
                         max_daily_loss=d.max_daily_loss, max_trades_per_day=d.max_trades_per_day,
                         min_reward_risk=d.min_reward_risk, cash_buffer_pct=d.cash_buffer_pct,
                         no_entries_before="09:05", no_entries_after="13:00", require_plan_for_buy=True)


def _rules_row(s, a):
    """Rules for an account whose row the caller has locked; older accounts get defaults once."""
    row = s.get(PaperRiskRule, a.id)
    if row is None:
        row = _new_rules_row(a)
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
            "no_entries_after": row.no_entries_after, "require_plan_for_buy": bool(row.require_plan_for_buy)}


def _account(s, user, lock=False):
    q = select(PaperAccount).where(PaperAccount.user == user)
    a = s.scalar(q.with_for_update() if lock else q)
    if not a: raise PaperTradeRejected("模擬帳戶不存在")
    return a


def risk_rules(user):
    with Session.begin() as s:
        return _rules_dict(_rules_row(s, _account(s, user, lock=True)))


def _decimal_field(value, label, places):
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise PaperTradeRejected(f"{label}無效") from None
    if not d.is_finite() or d.normalize().as_tuple().exponent < -places:
        raise PaperTradeRejected(f"{label}最多 {places} 位小數")
    return d


def update_risk_rules(user, **changes):
    from app.trading.risk_gate import EXCHANGE_WINDOW, parse_hhmm
    if set(changes) - set(RULE_FIELDS): raise PaperTradeRejected("不支援的風控欄位")
    changes = {k: v for k, v in changes.items() if v is not None}
    with Session.begin() as s:
        row = _rules_row(s, _account(s, user, lock=True))
        merged = {k: changes.get(k, getattr(row, k)) for k in RULE_FIELDS}
        loss = _decimal_field(merged["max_loss_per_trade"], "每筆最大虧損", 2)
        daily = _decimal_field(merged["max_daily_loss"], "當日虧損上限", 2)
        rr = _decimal_field(merged["min_reward_risk"], "最低報酬風險比", 2)
        buffer = _decimal_field(merged["cash_buffer_pct"], "現金保留比例", 2)
        trades = merged["max_trades_per_day"]
        try:
            before, after = parse_hhmm(merged["no_entries_before"]), parse_hhmm(merged["no_entries_after"])
        except ValueError as exc:
            raise PaperTradeRejected(str(exc)) from exc
        if loss <= 0 or daily < loss:
            raise PaperTradeRejected("每筆最大虧損須大於0，且當日虧損上限不可小於每筆上限")
        if not 0 <= rr <= 100 or not 0 <= buffer < 100:
            raise PaperTradeRejected("報酬風險比須在0到100，現金保留比例須在0到100之間（不含100）")
        if type(trades) is not int or not 1 <= trades <= 50:
            raise PaperTradeRejected("每日筆數須為1至50")
        if not EXCHANGE_WINDOW[0] <= before < after <= EXCHANGE_WINDOW[1]:
            raise PaperTradeRejected("進場時段須在 09:00–13:30 內，且開始早於結束")
        if type(merged["require_plan_for_buy"]) is not bool:
            raise PaperTradeRejected("require_plan_for_buy 須為 true/false")
        row.max_loss_per_trade, row.max_daily_loss, row.min_reward_risk, row.cash_buffer_pct = loss, daily, rr, buffer
        row.max_trades_per_day = trades
        row.no_entries_before, row.no_entries_after = merged["no_entries_before"], merged["no_entries_after"]
        row.require_plan_for_buy = merged["require_plan_for_buy"]
        return _rules_dict(row)


def _session_read(s):
    """Calendar reads on the caller's own connection, inside its transaction."""
    import json
    from app.db import Document

    def read(key, default=None):
        row = s.get(Document, key)
        return json.loads(row.payload) if row else default
    return read


def _day_context(s, a, day):
    """Today's entries and risk, from the ledger itself.

    Every BUY today counts as an entry (direct buys too). Risk used per stock is
    the larger of the planned stop loss and the realised loss, so a gap through
    the stop uses up more of the day's limit than the plan said.
    """
    from app.trading.risk_gate import DayContext, base_code
    from app.services.trading_calendar import session
    start, end = _day_bounds(day)
    buys = s.scalars(select(PaperOrder.symbol).where(PaperOrder.account_id == a.id, PaperOrder.side == "BUY",
                     PaperOrder.created_at >= start, PaperOrder.created_at < end)).all()
    planned = {}
    for p in s.scalars(select(PaperTradePlan).where(PaperTradePlan.account_id == a.id,
                       PaperTradePlan.trade_date == day, PaperTradePlan.status == "EXECUTED")).all():
        planned[base_code(p.symbol)] = planned.get(base_code(p.symbol), Decimal(0)) + p.max_loss
    realized = {}
    for symbol, pnl in s.execute(select(PaperRealizedPnl.symbol, PaperRealizedPnl.realized).where(
            PaperRealizedPnl.account_id == a.id, PaperRealizedPnl.trade_date == day)).all():
        realized[base_code(symbol)] = realized.get(base_code(symbol), Decimal(0)) + pnl
    used = sum((max(planned.get(code, Decimal(0)), -realized.get(code, Decimal(0)))
                for code in set(planned) | set(realized)), Decimal(0))
    return DayContext(trades_today=len(buys), risk_used_today=max(Decimal(0), used),
                      symbols_today=frozenset(buys), session_open=session(day, _session_read(s)))


def _now(now):
    from app.services.freshness import local_now
    return now or local_now()


def _held_value(s, a, symbol, price):
    """Market value of this code already held, across .TW/.TWO/bare aliases."""
    code = symbol.split(".")[0]
    rows = s.scalars(select(PaperPosition).where(PaperPosition.account_id == a.id,
                     PaperPosition.symbol.in_([code, code + ".TW", code + ".TWO"]))).all()
    return sum((r.quantity for r in rows), 0) * Decimal(str(price))


def _size_and_check(s, a, rules, symbol, entry, stop, target, asset_type, order_mode, now, *, shares=None):
    """Size (or re-verify a fixed share count) with current cash, fees and limits, then gate."""
    from app.services.freshness import TAIPEI
    from app.trading.risk_gate import check_entry
    from app.trading.sizing import SizingRejected, size_long
    day = now.astimezone(TAIPEI).date()
    limits = s.get(PaperRiskLimit, a.id)
    cfg = s.get(PaperFeeSetting, a.id)
    if not limits or not cfg: raise PaperTradeRejected("模擬帳戶設定不完整")
    context = _day_context(s, a, day)
    remaining = rules.max_daily_loss - context.risk_used_today
    budget = min(rules.max_loss_per_trade, remaining)
    common = dict(trade_date=day, asset_type=asset_type, order_mode=order_mode, cash=a.cash,
                  cash_buffer_pct=rules.cash_buffer_pct, max_order_value=limits.max_order_value,
                  max_position_value=limits.max_position_value,
                  position_value=_held_value(s, a, symbol, entry), fees=(cfg.mode, cfg.discount, cfg.minimum_fee))
    if budget <= 0:
        return {"verdict": "BLOCK", "reasons": ["當日虧損上限：今日風險額度已用完"], "checks": []}, None
    try:
        sized = size_long(entry, stop, target, max_loss=budget, **common)
    except (SizingRejected, InvalidOperation, ValueError) as exc:
        return {"verdict": "BLOCK", "reasons": [f"張數試算：{exc}"], "checks": []}, None
    if shares is not None and sized["shares"] < shares:
        # Re-verify the confirmed size; never shrink it silently.
        return {"verdict": "BLOCK", "checks": [], "reasons": [
            f"目前條件只容許 {sized['shares']} 股（{sized['binding_limit']}），少於計畫的 {shares} 股，請重新試算"]}, None
    if shares is not None:
        from app.trading.sizing import net_reward_risk
        reward, loss, rr = net_reward_risk(Decimal(sized["entry"]), Decimal(sized["stop"]), Decimal(sized["target"]),
                                           shares, asset_type=asset_type, order_mode=order_mode,
                                           trade_date=day, fees=common["fees"])
        sized = {**sized, "shares": shares, "estimated_stop_loss_twd": str(loss),
                 "net_profit_at_target_twd": str(reward), "net_reward_risk": format(rr, "f")}
    sized["symbol"] = symbol
    return check_entry(sized, rules, context, now), sized


def plan_trade(user, symbol, entry, stop, target, asset_type="STOCK", order_mode="REGULAR", now=None):
    """Size a long entry from its stop and run the risk gate. Stores the plan only on PASS."""
    from app.services.freshness import TAIPEI
    symbol = normalize_symbol(symbol)
    if order_mode not in ("REGULAR", "ODD_LOT", "DAY_TRADE"):
        raise PaperTradeRejected("試算僅支援整股、盤中零股、當沖")
    check_asset_type(symbol, asset_type)
    now = _now(now)
    with Session.begin() as s:
        a = _account(s, user, lock=True)
        if a.halted: raise PaperTradeRejected("模擬交易已緊急停止")
        row = _rules_row(s, a)
        result, sized = _size_and_check(s, a, _rules(row), symbol, entry, stop, target, asset_type, order_mode, now)
        plan_id = None
        if result["verdict"] == "PASS":
            p = PaperTradePlan(account_id=a.id, trade_date=now.astimezone(TAIPEI).date(), symbol=symbol,
                               asset_type=asset_type, order_mode=order_mode, entry=Decimal(sized["entry"]),
                               stop=Decimal(sized["stop"]), target=Decimal(sized["target"]),
                               quantity=sized["shares"], max_loss=Decimal(sized["estimated_stop_loss_twd"]),
                               net_reward_risk=Decimal(sized["net_reward_risk"]).quantize(Decimal("0.000001")),
                               status="PLANNED")
            s.add(p); s.flush(); plan_id = p.id
        return {**result, "plan_id": plan_id, "plan": sized, "rules": _rules_dict(row)}


def execute_plan(user, plan_id, now=None):
    """Fill a stored PASS plan at its entry, re-checked and settled in one transaction."""
    from datetime import timezone
    from app.services.freshness import TAIPEI
    now = _now(now)
    with Session.begin() as s:
        a = _account(s, user, lock=True)
        p = s.get(PaperTradePlan, plan_id, with_for_update=True) if type(plan_id) is int else None
        if not p or p.account_id != a.id: raise PaperTradeRejected("找不到這筆計畫")
        if p.status == "EXECUTED":
            return {"order_id": p.order_id, "status": "FILLED", "duplicate": True, "plan_id": p.id}
        if a.halted: raise PaperTradeRejected("模擬交易已緊急停止")
        if p.trade_date != now.astimezone(TAIPEI).date(): raise PaperTradeRejected("計畫已過期，請重新試算")
        verdict, sized = _size_and_check(s, a, _rules(_rules_row(s, a)), p.symbol, p.entry, p.stop, p.target,
                                         p.asset_type, p.order_mode, now, shares=p.quantity)
        if verdict["verdict"] != "PASS":
            raise PaperTradeRejected("風控阻擋：" + "；".join(verdict["reasons"]))
        # ':' is outside the public client_order_id alphabet, so callers cannot claim this id.
        fill = _fill(s, a, f"plan:{p.id}", p.symbol, "BUY", p.quantity, Decimal(p.entry),
                     p.asset_type, p.order_mode, now)
        p.status, p.order_id = "EXECUTED", fill["order_id"]
        p.max_loss = Decimal(sized["estimated_stop_loss_twd"])
        p.executed_at = now.astimezone(timezone.utc)
        return {**fill, "plan_id": p.id}
