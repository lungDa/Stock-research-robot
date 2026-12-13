"""Stop-distance position sizing for simulated Taiwan long entries.

Idea adapted from Jakeschincariol/day-trader-skill (MIT) trader-budget:
the stop decides the size. Rewritten for Taiwan lots, odd lots, tick grid,
commissions and securities transaction tax. Pure arithmetic; places nothing.
"""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_FLOOR, ROUND_HALF_UP

from app.day_trader.tick_costs import DAY_TRADE_TAX_END, stock_tick
from app.trading.fee_model import fee_breakdown

LOT = 1000
DAY_TRADE_SELL_TAX = Decimal("0.0015")


class SizingRejected(ValueError):
    pass


def _price(value, label):
    try:
        price = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise SizingRejected(f"{label}無效") from None
    if not price.is_finite() or price <= 0 or price.normalize().as_tuple().exponent < -2:
        raise SizingRejected(f"{label}必須為正且最多兩位小數")
    return price


def _money(value, label, *, allow_zero=False):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise SizingRejected(f"{label}無效") from None
    if not number.is_finite() or number < 0 or (number == 0 and not allow_zero):
        raise SizingRejected(f"{label}無效")
    return number


def etf_tick(price):
    return Decimal("0.01") if price < 50 else Decimal("0.05")


def tick_for(price, asset_type, trade_date):
    return stock_tick(price, trade_date) if asset_type == "STOCK" else etf_tick(price)


def on_tick_grid(price, asset_type, trade_date):
    return price % tick_for(price, asset_type, trade_date) == 0


def day_trade_tax(price, shares, trade_date):
    """Reduced tax on a same-day stock round trip, or None once the reduction has ended."""
    if trade_date > DAY_TRADE_TAX_END:
        return None
    return (Decimal(str(price)) * shares * DAY_TRADE_SELL_TAX).quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def round_trip_loss(entry, stop, shares, *, asset_type, order_mode, trade_date, fees):
    """Loss in TWD if bought at entry and sold exactly at exit, fees and tax included.

    A DAY_TRADE plan assumes the position is closed the same day; the paper
    ledger applies the reduced tax only to a sell it can pair with today's buys.
    """
    mode, discount, minimum = fees
    buy = fee_breakdown(entry, shares, "BUY", asset_type, mode, discount, minimum)
    sell = fee_breakdown(stop, shares, "SELL", asset_type, mode, discount, minimum)
    tax = sell["transaction_tax"]
    if order_mode == "DAY_TRADE" and asset_type == "STOCK":
        reduced = day_trade_tax(stop, shares, trade_date)
        if reduced is not None:
            tax = reduced
    return buy["gross"] - sell["gross"] + buy["broker_fee"] + sell["broker_fee"] + tax


def net_reward_risk(entry, stop, target, shares, **fee_args):
    """(net profit at target) / (net loss at stop), both after fees and tax."""
    risk = round_trip_loss(entry, stop, shares, **fee_args)
    reward = -round_trip_loss(entry, target, shares, **fee_args)
    if risk <= 0:
        raise SizingRejected("停損虧損計算異常")
    return reward, risk, reward / risk


def size_long(entry, stop, target, *, trade_date, asset_type="STOCK", order_mode="REGULAR",
              max_loss, cash, cash_buffer_pct, max_order_value, max_position_value,
              position_value=Decimal(0), fees=("STANDARD", "1", "20")):
    """Return the largest share count that fits every limit, and which limit decided it."""
    if not isinstance(trade_date, date) or isinstance(trade_date, datetime):
        raise SizingRejected("交易日期無效")
    if asset_type not in ("STOCK", "ETF"):
        raise SizingRejected("商品類別無效")
    if order_mode not in ("REGULAR", "ODD_LOT", "DAY_TRADE"):
        raise SizingRejected("試算僅支援整股、盤中零股、當沖")
    if order_mode == "DAY_TRADE" and asset_type != "STOCK":
        raise SizingRejected("當沖試算僅支援普通股票")
    entry, stop, target = (_price(v, n) for v, n in ((entry, "進場價"), (stop, "停損價"), (target, "停利價")))
    for price, label in ((entry, "進場價"), (stop, "停損價"), (target, "停利價")):
        if not on_tick_grid(price, asset_type, trade_date):
            raise SizingRejected(f"{label}不在升降單位上（{tick_for(price, asset_type, trade_date)} 元）")
    if stop >= entry:
        raise SizingRejected("停損價必須低於進場價（僅支援做多）")
    if target <= entry:
        raise SizingRejected("停利價必須高於進場價")
    if entry - stop < tick_for(stop, asset_type, trade_date):
        raise SizingRejected("停損距離小於一個升降單位")
    max_loss = _money(max_loss, "每筆最大虧損")
    cash = _money(cash, "可用現金", allow_zero=True)
    buffer_pct = _money(cash_buffer_pct, "現金保留比例", allow_zero=True)
    if buffer_pct >= 100:
        raise SizingRejected("現金保留比例須小於100")
    max_order_value = _money(max_order_value, "單筆上限")
    max_position_value = _money(max_position_value, "單檔上限")
    position_value = _money(position_value, "既有持倉市值", allow_zero=True)

    unit = 1 if order_mode == "ODD_LOT" else LOT
    ceiling_units = 999 if order_mode == "ODD_LOT" else 1000  # 1000 lots = 1,000,000 shares
    spendable = cash * (1 - buffer_pct / 100)
    caps = {
        "交易單位上限": Decimal(ceiling_units * unit),
        "每筆最大虧損": (max_loss / (entry - stop)),
        "單筆上限": max_order_value / entry,
        "單檔上限": max(Decimal(0), max_position_value - position_value) / entry,
        "現金（扣除保留）": spendable / entry,
    }
    units = {name: int((value / unit).to_integral_value(rounding=ROUND_FLOOR)) for name, value in caps.items()}
    binding = min(units, key=units.get)
    count = min(units.values())
    fee_args = dict(asset_type=asset_type, order_mode=order_mode, trade_date=trade_date, fees=fees)
    mode, discount, minimum = fees
    # Fees can push a share count just over the loss or cash limit; step down until both fit.
    while count > 0:
        shares = count * unit
        loss = round_trip_loss(entry, stop, shares, **fee_args)
        cost = -fee_breakdown(entry, shares, "BUY", asset_type, mode, discount, minimum)["net_cash"]
        if loss <= max_loss and cost <= spendable:
            break
        binding = "每筆最大虧損" if loss > max_loss else "現金（扣除保留）"
        count -= 1
    if count <= 0:
        reason = {"交易單位上限": "交易單位上限為零",
                  "每筆最大虧損": "停損太遠，每筆最大虧損（或今日剩餘風險額度）連最小單位都放不下",
                  "單筆上限": "單筆上限連最小單位都放不下",
                  "單檔上限": "此檔已達單檔持倉上限",
                  "現金（扣除保留）": "扣除現金保留後，可用現金不足最小單位"}[binding]
        if order_mode != "ODD_LOT" and binding != "單檔上限":
            reason += "；可改用盤中零股試算"
        raise SizingRejected(reason)
    shares = count * unit
    reward, loss, net_rr = net_reward_risk(entry, stop, target, shares, **fee_args)
    if reward <= 0:
        raise SizingRejected(f"到停利價扣除費稅後仍不賺錢（{reward} 元），請拉高停利或減少零股手續費影響")
    return {
        "shares": shares,
        "lots": shares // LOT if unit == LOT else None,
        "binding_limit": binding,
        "entry": str(entry), "stop": str(stop), "target": str(target),
        "order_value": str(entry * shares),
        "estimated_stop_loss_twd": str(loss),
        "net_profit_at_target_twd": str(reward),
        "risk_per_share": str(entry - stop),
        "net_reward_risk": format(net_rr, "f"),
        "net_reward_risk_display": str(net_rr.quantize(Decimal("0.01"), rounding=ROUND_FLOOR)),
        "gross_reward_risk": str(((target - entry) / (entry - stop)).quantize(Decimal("0.01"), rounding=ROUND_FLOOR)),
        "stop_order_active": False,
        "asset_type": asset_type, "order_mode": order_mode,
        "note": "模擬試算；停損只用於試算，不會自動出場，跳空或急跌時實際虧損可能更大",
    }
