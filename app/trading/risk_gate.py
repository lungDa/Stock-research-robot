"""Pre-trade PASS/BLOCK gate for simulated Taiwan long entries.

Rules adapted from Jakeschincariol/day-trader-skill (MIT) trader-risk. A BLOCK
is final for that plan. Exits (sells of shares already held) never go through
this gate, so getting out is never blocked by a day limit.
"""
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal

from app.services.freshness import TAIPEI

DEFAULT_WINDOW = (time(9, 5), time(13, 0))
EXCHANGE_WINDOW = (time(9, 0), time(13, 30))  # regular and odd-lot intraday session


@dataclass(frozen=True)
class RiskRules:
    max_loss_per_trade: Decimal
    max_daily_loss: Decimal
    max_trades_per_day: int
    min_reward_risk: Decimal
    cash_buffer_pct: Decimal
    no_entries_before: time = DEFAULT_WINDOW[0]
    no_entries_after: time = DEFAULT_WINDOW[1]


@dataclass(frozen=True)
class DayContext:
    """What already happened today, from the paper ledger."""
    trades_today: int
    risk_used_today: Decimal
    symbols_today: frozenset
    session_open: bool | None  # None = calendar unavailable


def check_entry(plan, rules, context, now):
    """plan: sizing result plus 'symbol'. Returns verdict, checks and reasons."""
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    local = now.astimezone(TAIPEI)
    loss = Decimal(plan["estimated_stop_loss_twd"])
    rr = Decimal(plan["net_reward_risk"])
    checks = []

    def add(name, ok, detail):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    add("停損", Decimal(plan["stop"]) < Decimal(plan["entry"]), "停損價低於進場價")
    add("每筆虧損", loss <= rules.max_loss_per_trade,
        f"停損虧損 {loss:.0f} 元 / 上限 {rules.max_loss_per_trade:.0f} 元")
    add("報酬風險比（扣費稅）", rr >= rules.min_reward_risk,
        f"{rr.quantize(Decimal('0.01'), rounding='ROUND_FLOOR')} / 最低 {rules.min_reward_risk}")
    after = context.risk_used_today + loss
    add("當日虧損上限", after <= rules.max_daily_loss,
        f"今日已用 {context.risk_used_today:.0f} 元，加這筆 {after:.0f} 元 / 上限 {rules.max_daily_loss:.0f} 元")
    add("每日筆數", context.trades_today < rules.max_trades_per_day,
        f"今日已進場 {context.trades_today} 筆 / 上限 {rules.max_trades_per_day} 筆")
    add("重複進場", base_code(plan["symbol"]) not in {base_code(x) for x in context.symbols_today},
        "同一檔今日只進場一次")
    if context.session_open is None:
        add("交易日", False, "缺少可核對的交易日曆")
    else:
        add("交易日", context.session_open, "今日為交易日" if context.session_open else "今日休市")
    start = max(rules.no_entries_before, EXCHANGE_WINDOW[0])
    end = min(rules.no_entries_after, EXCHANGE_WINDOW[1])
    in_window = start <= local.time() < end
    add("進場時段", in_window,
        f"現在 {local:%H:%M}，允許 {start:%H:%M}–{end:%H:%M}")
    reasons = [f"{c['check']}：{c['detail']}" for c in checks if not c["ok"]]
    return {"verdict": "BLOCK" if reasons else "PASS", "checks": checks, "reasons": reasons,
            "checked_at": local.isoformat(timespec="seconds")}


def base_code(symbol):
    return symbol.split(".")[0]


def default_rules(initial_cash):
    cash = Decimal(str(initial_cash))
    per_trade = max(Decimal("1"), (cash / 100).quantize(Decimal("1")))
    return RiskRules(max_loss_per_trade=per_trade,
                     max_daily_loss=max(per_trade, (cash * 3 / 100).quantize(Decimal("1"))),
                     max_trades_per_day=3, min_reward_risk=Decimal("1.2"),
                     cash_buffer_pct=Decimal("10"))


def parse_hhmm(value):
    if not isinstance(value, str):
        raise ValueError("時間格式須為 HH:MM")
    try:
        parsed = datetime.strptime(value, "%H:%M").time()
    except ValueError:
        raise ValueError("時間格式須為 HH:MM") from None
    return parsed
