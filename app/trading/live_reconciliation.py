"""Order/trade report reconciliation for the live executor (moved out of live_executor.py, unchanged).

ReconciliationMixin holds Executor.reconcile and Executor.account exactly as they were; the
Executor class inherits them, so every call, attribute and ledger write stays the same.
Third step of the split planned in plans/2026-12-18-交易執行器拆分評估.md. Settlement stays in
live_executor.py for now: its tests patch names there (position) and it raises Halt.
"""
import json
import re
from datetime import timedelta
from decimal import Decimal

from app.trading import live_ledger as ledger
from app.trading.live_calculations import _dec, _int, _trade_day, _yuanta_date, basket_matches, basket_shape, money

# An order the broker still shows as 20 (委託成功, i.e. not cancelled/failed) after the close
# is final only when its fills stayed the same over this long after 13:40. The SDK has no
# "ended at the close" status for a normal ROD order (GetOrderTradeReport spec: 0/5/10/20/24/25/30),
# so waiting for a terminal status would freeze every day a sell does not fill.
SETTLE_STABLE = timedelta(minutes=10)
ORDER_NO = re.compile(r"[0-9A-Za-z]{5,6}")  # Same rule as the provider's reply parser.
TERMINAL_STATUS = (10, 24, 25, 30)  # failed, expired, price-stabilisation expired, cancelled


class ReconciliationMixin:
    def reconcile(self, today, settling=False, local=None):
        """Match today's orders to the broker report. Records which ones are complete and consistent."""
        report = self._report if isinstance(self._report, dict) else {}
        self._seen = {}
        reads, self._settle_ok = {}, {}
        stk_orders = [o for o in report.get("StkOrderList") or [] if _yuanta_date(o.get("TradeDate")) == today]
        trades = [t for t in report.get("StkTradeList") or [] if _trade_day(t.get("DateTime")) == today]
        by_basket, by_no = {}, {}
        for item in stk_orders:
            basket = str(item.get("BasketNo") or "").strip()
            number = str(item.get("OrderNo") or "").strip()
            if basket:
                by_basket.setdefault(basket, []).append(item)
            if number:
                by_no.setdefault(number, []).append(item)
        todays = [o for o in self.orders_on(today.isoformat()) if o.state not in ("rejected", "closed")]
        ours = {o.request_id.lower(): o.request_id for o in todays}
        matched, claims = {}, {}
        for order in todays:
            if order.order_no:
                # The number came from our own accepted send (or an earlier basket match). Yuanta
                # rewrites BasketNo on its side, so the number decides; every other field is checked below.
                found = by_no.get(order.order_no) or []
            else:
                found = [i for basket, items in by_basket.items() if basket_matches(basket, order.request_id)
                         for i in items]
                for item in found:  # The number the basket points at must name exactly that one row.
                    number = str(item.get("OrderNo") or "").strip()
                    if number and len(by_no.get(number, [])) != 1:
                        found = found + [i for i in by_no[number] if i is not item]
            matched[order.request_id] = found
            for item in found:
                number = str(item.get("OrderNo") or "").strip()
                if number:
                    claims.setdefault(number, set()).add(order.request_id)
        for order in todays:
            row = self.intent(order.intent_id)
            found = matched[order.request_id]
            if not found:
                continue
            for item in found:
                basket = str(item.get("BasketNo") or "").strip()
                self.counters.basket_shapes.add(basket_shape(basket, order.request_id))
                number = str(item.get("OrderNo") or "").strip()
                other = ours.get(basket.lower())
                if (number and len(claims.get(number, ())) != 1) or (other and other != order.request_id):
                    found = None
                    break
            if found is None:  # Two of our orders point at one report row: trust neither.
                self.freeze(row, "report_claimed_twice", "委託回報同時對到兩筆委託")
                continue
            if not ledger.intact(order):
                self.freeze(row, "ledger_changed", "委託紀錄被改動過")
                continue
            if len(found) != 1:
                self.freeze(row, "duplicate_report", "委託回報有重複的單")
                continue
            item = found[0]
            number = str(item.get("OrderNo") or "").strip()
            if not number:
                continue  # Not numbered yet: wait for a later report (unsettled until then).
            if not ORDER_NO.fullmatch(number):
                self.freeze(row, "report_order_no", "委託回報的委託書號格式不對")
                continue
            market = self.market_of(json.loads(row.payload)) if row is not None else ""
            problem = self.mismatch(order, item, self.account(), market)
            filled = _int(item.get("OkQty"))
            status = _int(item.get("OrderStatus"))
            if not problem and order.order_no and number != order.order_no:
                problem = "order_no"
            if not problem and (filled is None or filled < order.filled or status is None):
                problem = "fills"
            mine = [t for t in trades if str(t.get("OrderNo") or "").strip() == number]
            if not problem and any(self.trade_mismatch(order, t, self.account(), market) for t in mine):
                problem = "trade_identity"
            if not problem:
                limit = Decimal(order.price)
                for trade in mine:
                    qty, px = _int(trade.get("OkQty")), _dec(trade.get("SPrice"))
                    if not qty or qty <= 0 or px is None or px <= 0 or \
                            (order.side == "buy" and px > limit) or (order.side == "sell" and px < limit):
                        problem = "trade_values"
                        break
            if problem:
                self.freeze(row, "report_" + problem, f"委託回報與送出內容不符（{problem}）")
                continue
            values = {"order_no": number, "report_status": status}
            found_now = None
            if order.state in ("submitting", "unknown"):
                values["state"] = "accepted"
                # The run that sent it died or got no clear answer: the owner never saw the number.
                found_now = (f"{order.request_id}:accepted", row.owner,
                             f"已在元大查到 {order.symbol} {'買進' if order.side == 'buy' else '賣出'}"
                             f"{'零股' if order.board == 'odd' else '整股'} {order.shares} 股 @ {money(order.price)}"
                             f"（委託書號 {number}）。")
            traded = sum(_int(t.get("OkQty")) for t in mine)
            consistent = traded == filled
            if consistent:  # Only take fills when the trade list adds up to the order's total.
                cost = sum((_dec(t.get("SPrice")) * _int(t.get("OkQty")) for t in mine), Decimal("0"))
                values.update(filled=filled, filled_value=f"{cost:.4f}")
                if filled > order.filled:
                    self.notice(row, f"{order.request_id}:fill:{filled}",
                                f"{order.symbol} {'買進' if order.side == 'buy' else '賣出'}成交 {filled}/{order.shares} 股。")
            if ledger.move_order(order, notice=found_now, **values):
                self._seen[order.request_id] = consistent
                if consistent and settling:
                    # Final when the broker says so, when fully filled, or when the fills of an
                    # order shown as 20 stayed the same for SETTLE_STABLE after the close.
                    first = self._settle_read.get(order.request_id)
                    if first is None or first[:2] != (filled, status):
                        first = (filled, status, local)
                    reads[order.request_id] = first
                    self._settle_ok[order.request_id] = (
                        status in TERMINAL_STATUS or filled == order.shares
                        or (status == 20 and local - first[2] >= SETTLE_STABLE))
        if settling:
            self._settle_read = reads

    def account(self):
        return str(getattr(getattr(self.broker, "settings", None), "account", "") or "").strip().upper()
