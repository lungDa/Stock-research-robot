"""Before an unfilled buy is placed again on a later session: did the broker really not fill it?

A day is settled from the order report, and an order still shown as open counts as ended once its
fills stayed the same for ten minutes after the close (Yuanta has no "ended" status for it). A fill
reported later than that would be missed, and the same shares bought a second time. Yuanta's
unrealized-position detail lists every lot still held with its trade date, so the next session can
compare: more shares bought that day than the ledger knows means "do not buy again".

What it cannot see: lots of that day the owner already sold in the App, and two queries that are both
still on an older state that happens to match what the ledger knows.
"""
from datetime import datetime

from app.trading.live_calculations import _int, reached_broker

HELD = "rebuy_held"      # LiveIntent.reason once more shares showed up: no more buying, for good.
CHECKED = "rebuy_checked"   # LiveOrder.code: the broker's lots agreed once; never judged again.
FAILURES_PER_DAY = 2     # A failed query ends the broker session; do not use up the day's restarts.
TEXT = {
    "bought_more": "元大顯示先前掛單那天買進的股數比系統紀錄多，可能那筆其實已經買到，或你自己在 App 買過",
    "not_updated": "元大的持股明細比系統已知的買進少，可能還沒更新，或你在 App 賣過",
    "sold_since": "那天之後賣出過同一檔，元大的持股明細無法確認那天實際買了幾股",
    "incomplete": "元大的持股明細和庫存總數對不上",
    "unreadable": "元大的持股明細讀不到或格式不對",
}


def unproven(orders, today):
    """This intent's buys of its last earlier buy day that ended without being filled in full, unless
    that day already passed (CHECKED). Days before it passed when that later buy was placed."""
    buys = [o for o in orders if o.side == "buy" and o.trade_date < today and reached_broker(o)]
    last = max((o.trade_date for o in buys), default="")
    return [o for o in buys if o.trade_date == last and o.state == "closed" and o.filled < o.shares
            and o.code != CHECKED]


def failure_key(today):
    return f"trade:rebuy:failed:{today}"


def _list(reply, name):
    """The reply's rows; None when it does not have the list at all."""
    if not isinstance(reply, dict) or name not in reply:
        return None
    rows = reply[name] or []
    return rows if isinstance(rows, list) and all(isinstance(r, dict) for r in rows) else None


def _shares(rows, symbol):
    """[(row, shares)] of the cash position in symbol; None when a row cannot be read."""
    out = []
    for row in rows:
        code, kind, shares = str(row.get("StkCode") or "").strip(), _int(row.get("TradeKind")), _int(row.get("StockQty"))
        if not code or kind is None or (code == symbol and (shares is None or shares < 0)):
            return None
        if code == symbol and kind == 0:
            out.append((row, shares))
    return out


def problem(detail, summary, symbol, day, orders, today):
    """'' when the broker's lots agree that nothing more was bought on `day`, else a TEXT code.

    orders: every ledger order (all intents: lots do not say which order they came from)."""
    lots, stock = _list(detail, "UnGainLossDetailList"), _list(summary, "StkStoreList")
    if lots is None or not stock:      # An account with no stock at all looks like a cut-off reply.
        return "unreadable"
    lots, stock = _shares(lots, symbol), _shares(stock, symbol)
    if lots is None or stock is None:
        return "unreadable"
    held = 0
    for row, shares in lots:
        try:
            when = datetime.strptime(str(row.get("TradeDate")).strip()[:10], "%Y/%m/%d").date().isoformat()
        except ValueError:
            return "unreadable"
        held += shares if when == day else 0
    mine = [o for o in orders if o.symbol == symbol]
    bought = sum(o.filled for o in mine if o.side == "buy" and o.trade_date == day)
    sold = sum(o.filled for o in mine if o.side == "sell" and o.trade_date == today)
    if held > bought:
        return "bought_more"
    if any(o.side == "sell" and day < o.trade_date < today and reached_broker(o) for o in mine):
        return "sold_since"   # Not judged before a session with sells: a late sell report could hide a late buy.
    if sum(shares for _, shares in lots) < sum(shares for _, shares in stock):
        return "incomplete"
    # Every share of that day we know of is either still held or was sold by us since. More sells
    # than that took other lots, maybe hidden ones of that day: no longer comparable.
    left_by_sells = bought - held
    return "sold_since" if sold > left_by_sells else "not_updated" if sold < left_by_sells else ""
