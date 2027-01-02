"""End-of-day settlement for the live executor (moved out of live_executor.py, unchanged).

SettlementMixin holds Executor.close_day, settle, unsettled and settling_done exactly as
they were (AST-identical; tests/test_live_executor.py checks it). Executor inherits them.
Fourth step of plans/2026-12-18-交易執行器拆分評估.md.

``position`` and ``buy_rule`` are looked up in live_executor at call time, as before the
move: tests replace ``live_executor.position`` / ``live_executor.buy_rule`` and settlement
must keep seeing the replacement. Every other name is the same object live_executor uses.
"""
import json
from decimal import ROUND_HALF_UP, Decimal

from app.trading import live_ledger as ledger
from app.trading.live_calculations import buy_left, buy_stop, money, position_problem
from app.trading.live_common import Halt
from app.trading.live_rebuy_check import HELD
from app.trading.order_intents import BUY_RULE_SESSION_DAY

FINAL = frozenset(ledger.FINAL_STATES)   # Same value as live_executor.FINAL.


def position(orders):
    from app.trading import live_executor   # Late: the executor module's current binding.
    return live_executor.position(orders)


def buy_rule(row, intent):
    from app.trading import live_executor
    return live_executor.buy_rule(row, intent)


class SettlementMixin:
    def close_day(self, today, late=False):
        """Settle today once final reports cover every order. Safe to run any number of times.

        Waits while an order is not final yet; at SETTLE_BY (``late``) it freezes instead."""
        today_iso = today.isoformat()
        for row in self.unsettled(today, self.live_rows()):  # Authenticated rows only.
            if not self.trusted(row):
                continue
            intent = json.loads(row.payload)
            orders = [o for o in self.orders_for(row.id) if o.trade_date == today_iso]
            sent = [o for o in orders if o.state != "rejected"]
            if any(not self._settle_ok.get(o.request_id) for o in sent if o.state != "closed"):
                if late:
                    self.freeze(row, "order_unresolved", "收盤後有委託在回報裡找不到、還沒結束或成交數對不起來")
                continue
            for order in sent:
                if order.state != "closed" and not ledger.move_order(order, state="closed"):
                    self.freeze(row, "settle_race", "結算時紀錄被同時改動")
                    break
            else:
                self.settle(row, intent, today_iso, orders)

    def settle(self, row, intent, today_iso, orders):
        rule = buy_rule(row, intent)
        if rule is None and row.state != "cancel_requested":  # A cancel finishes whatever the rule.
            self.freeze(row, "unknown_buy_rule", "買進規則無法辨識")
            return
        bought, cost, sold = position(self.orders_for(row.id))
        problem = position_problem(intent, bought, sold)
        if problem:  # More bought than confirmed, or more sold than bought: nothing adds up any more.
            self.freeze(row, "position_" + problem, f"持股數字異常（買進 {bought}、賣出 {sold}）")
            return
        values = {"reconciled_through": today_iso, "bought": bought, "cost": f"{cost:.4f}", "sold": sold}
        buys = [o for o in orders if o.side == "buy"]
        if row.state == "cancel_requested":
            values.update(state="cancelled", reason="owner_cancel")
            text = f"下單 {row.id[:8]} 已取消。目前這筆持有 {bought - sold} 股，之後不會再掛單。"
        # At the close a session-only order has nothing left to buy (no day given: no buying day left).
        left = sum(buy_left(intent, self.orders_for(row.id), rule).values())
        stop = buy_stop(self.orders_for(row.id))
        later = f"沒買到的 {left} 股下個交易日開盤繼續以 {money(Decimal(intent['buy_price']))} 掛買單"
        if row.reason == HELD:
            later = f"沒買到的 {left} 股已停止續掛，需要的話請取消後重新下單"
        stop_word = {"buy_rejected": "買單被元大拒絕或失敗", "buy_deleted_at_broker": "買單在元大被刪除"}.get(stop, "")
        if row.state == "cancel_requested":
            pass
        elif stop and bought <= sold:
            values.update(state="done", reason=stop)
            text = f"{intent['symbol']} {stop_word}，之後不再掛買單，這筆已結束" + (
                f"（已買 {bought} 股、已全部賣出）。" if bought else "，需要的話請重新下單。")
        elif stop and row.reason != stop:  # Said once, on the day buying stopped.
            values.update(state="holding", reason=stop)
            text = (f"{intent['symbol']} {stop_word}，之後不再掛買單；已買 {bought} 股、已賣 {sold} 股，"
                    f"剩 {bought - sold} 股下個交易日開盤掛賣單。")
        elif bought == 0 and rule == BUY_RULE_SESSION_DAY:
            sent_any = [o for o in buys if o.state != "rejected"]
            values.update(state="done", reason="not_filled" if sent_any else "not_sent")
            text = (f"{intent['symbol']} 買單今天沒有成交，這筆只在買進日掛買單，已結束。" if sent_any
                    else f"{intent['symbol']} 今天沒有送出買單，這筆已結束，請重新下單。")
        elif bought == 0:
            values["state"] = "active"
            text = f"{intent['symbol']} 買單今天沒有成交，{later}。"
        elif sold >= bought and left == 0:
            values.update(state="done", reason="sold_out")
            text = f"{intent['symbol']} 已全部賣出 {sold} 股。"
        else:
            values["state"] = "holding"
            avg = (cost / bought).quantize(Decimal("0.01"), ROUND_HALF_UP)
            text = (f"{intent['symbol']} 今日收盤：買進 {bought} 股（均價 {money(avg)}），已賣 {sold} 股"
                    + (f"，剩 {bought - sold} 股，下個交易日開盤掛賣單" if bought > sold else ""))
            text += f"；{later}。" if left else "。"
        # Nothing happened today (e.g. out of range) and nothing ended: no message.
        quiet = row.state in ("active", "holding") and not orders and values.get("state") not in FINAL
        if ledger.move_intent(row, notice=None if quiet else (f"{row.id}:close:{today_iso}", text), **values):
            self.counters.closed_days += 1

    @staticmethod
    def unsettled(today, live=None):
        """Intents that still have to be settled for today (the run keeps going until none is left)."""
        today_iso = today.isoformat()
        rows = []
        for row in (ledger.live_intents() if live is None else live):
            if row.state not in ("active", "holding", "cancel_requested") or row.reconciled_through == today_iso:
                continue
            try:
                session = json.loads(row.payload)["session"]
            except (KeyError, TypeError, ValueError):
                session = ""
            if row.state == "active" and session > today_iso:
                continue
            rows.append(row)
        return rows

    def settling_done(self, today):
        """True only when authenticated rows show nothing left to settle (a bad read keeps the run going)."""
        try:
            return not self.unsettled(today, self.live_rows())
        except Halt:
            return False
