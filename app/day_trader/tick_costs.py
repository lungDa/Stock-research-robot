"""Taiwan ordinary-stock price grid and simulated execution costs (research only)."""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
import re

from app.services.freshness import TAIPEI
from app.trading.fee_model import fee_breakdown

SLIPPAGE_BPS = (0, 5, 10)
MIN_PRICE = Decimal("0.01")
MODEL_START = date(2017, 4, 28)  # Supported historical coverage, not the tick rule's origin.
HIGH_PRICE_CHANGE = date(2027, 7, 5)
DAY_TRADE_TAX_END = date(2027, 12, 31)
STOCK_TICK_BANDS = tuple((Decimal(limit), Decimal(step)) for limit, step in (
    ("10", "0.01"), ("50", "0.05"), ("100", "0.1"), ("500", "0.5"), ("1000", "1"),
))


def _price(value):
    try:
        price = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("expected a finite positive price") from exc
    if not price.is_finite() or price <= 0:
        raise ValueError("expected a finite positive price")
    return price


def stock_tick(price, trade_date):
    """Minimum price increment for ordinary TWSE/TPEx stocks on a Taiwan date."""
    price = _price(price)
    if not isinstance(trade_date, date) or isinstance(trade_date, datetime) or trade_date < MODEL_START:
        raise ValueError("unsupported Taiwan trade date")
    for upper, step in STOCK_TICK_BANDS:
        if price < upper:
            return step
    return Decimal("5") if trade_date < HIGH_PRICE_CHANGE else Decimal("1")


def adverse_tick_price(price, side, trade_date):
    """Round a buy up or a sell down; return None if no adverse sell tick exists."""
    price = _price(price)
    step = stock_tick(price, trade_date)
    if side not in {"BUY", "SELL"}:
        raise ValueError("side must be BUY or SELL")
    rounding = ROUND_CEILING if side == "BUY" else ROUND_FLOOR
    # Every tier boundary is a multiple of the neighboring steps.
    rounded = (price / step).to_integral_value(rounding=rounding) * step
    return rounded if rounded >= MIN_PRICE else None


def round_trip_tick_costs(symbol, timestamp, entry, exit_price, shares):
    """Reprice existing same-session hypothetical fills; never changes triggers.

    Only ordinary stocks are supported. The caller confirms the instrument
    class, and an explicit .TW/.TWO symbol plus a Taiwan-local date is required.
    """
    if timestamp.utcoffset() is None:
        raise ValueError("expected a timezone-aware timestamp")
    trade_date = timestamp.astimezone(TAIPEI).date()
    if not re.fullmatch(r"[0-9]{4,6}[A-Z]?\.(?:TW|TWO)", symbol.upper()) or trade_date < MODEL_START:
        return None
    if type(shares) is not int or shares <= 0:
        raise ValueError("shares must be a positive integer")
    entry, exit_price = _price(entry), _price(exit_price)
    scenarios = {}
    for bps in SLIPPAGE_BPS:
        fraction = Decimal(bps) / 10000
        buy_price = adverse_tick_price(entry * (1 + fraction), "BUY", trade_date)
        sell_price = adverse_tick_price(exit_price * (1 - fraction), "SELL", trade_date)
        if sell_price is None:
            scenarios[str(bps)] = {"status": "no_adverse_sell_tick"}
            continue
        buy = fee_breakdown(buy_price, shares, "BUY", "STOCK")
        sell = fee_breakdown(sell_price, shares, "SELL", "STOCK")
        gross = sell["gross"] - buy["gross"]
        net = sell["net_cash"] + buy["net_cash"]
        row = {
            "status": "modeled",
            "buy_price": str(buy_price),
            "sell_price": str(sell_price),
            "gross_twd": str(gross),
            "commission_twd": str(buy["broker_fee"] + sell["broker_fee"]),
            "sell_tax_twd": str(sell["transaction_tax"]),
            "net_twd": str(net),
        }
        if trade_date <= DAY_TRADE_TAX_END:
            reduced = (sell["gross"] * Decimal("0.0015")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            row["if_day_trade_eligible_sell_tax_twd"] = str(reduced)
            row["if_day_trade_eligible_net_twd"] = str(net + sell["transaction_tax"] - reduced)
        scenarios[str(bps)] = row
    return scenarios


def tick_net_by_slippage(scenarios):
    return {bps: row.get("net_twd") for bps, row in scenarios.items()}
