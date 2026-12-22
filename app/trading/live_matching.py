"""Report matching rules for the live executor (moved out of live_executor.py, unchanged).

Pure functions: does one Yuanta order report or trade row belong to one of our ledger
orders exactly? Any field that differs stops settlement. No I/O, no ledger writes.
Second step of the split planned in plans/2026-12-18-交易執行器拆分評估.md.
"""
from decimal import Decimal

from app.trading.live_calculations import _dec, _int, market_ok

ODD_APCODES = (4, 99)          # 盤中零股 is reported as 4 or 99


def trade_mismatch(order, trade, account, market=""):
    """A trade row that does not belong to this order exactly (any field) stops settlement."""
    price = _dec(trade.get("OPrice"))
    return (str(trade.get("CompanyNo") or "").strip() != order.symbol
            or not market_ok(trade.get("MarketNo"), market)
            or str(trade.get("Account") or "").strip().upper() != account
            or str(trade.get("BS") or "").strip() != ("B" if order.side == "buy" else "S")
            or _int(trade.get("OrderType")) != 0
            or price is None or abs(price - Decimal(order.price)) > Decimal("0.0001"))


def mismatch(order, item, account="", market=""):
    if str(item.get("CompanyNo") or "").strip() != order.symbol:
        return "symbol"
    if not market_ok(item.get("MarketNo"), market):
        return "market"
    if str(item.get("Account") or "").strip().upper() != account:
        return "account"
    if _int(item.get("OrderType")) != 0:  # 0 = 現貨 (cash), never margin
        return "order_type"
    if str(item.get("BS") or "").strip() != ("B" if order.side == "buy" else "S"):
        return "side"
    apcode = _int(item.get("APCode"))
    if (order.board == "regular" and apcode != 0) or (order.board == "odd" and apcode not in ODD_APCODES):
        return "board"
    price = _dec(item.get("Price"))
    if price is None or abs(price - Decimal(order.price)) > Decimal("0.0001"):
        return "price"
    # Reports count shares (Yuanta: 5 lots reported as 5000). Anything else stops here.
    if _int(item.get("OR_QTY")) != order.shares:
        return "quantity"
    filled = _int(item.get("OkQty"))
    if filled is None or filled < 0 or filled > order.shares:
        return "overfill"
    return ""
