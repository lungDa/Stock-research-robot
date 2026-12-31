"""Executes armed LINE-card orders through one logged-in SPARK session.

Owner's rules (2026-12-16):
* Buy day (the intent's session): place a resting limit ROD buy at the buy
  price for every leg (regular lots and intraday odd lot), from 09:00 or as
  soon as the executor runs that session. Every leg is checked first; if any
  leg fails, nothing is sent.
* No sell on the buy day (intraday odd lots cannot be day-traded). From the
  next session on, every session, place a resting limit ROD sell for the
  shares still held, at min(sell price, gain% above the average fill), never
  below that target, until everything is sold or the owner cancels on LINE.

Safety:
* One executor at a time (database lease, renewed every pass).
* An order for one leg and one day is reserved in the ledger BEFORE it is sent
  and is never sent twice; the intent's state and the kill switch are re-read
  right before every send.
* Fills and positions are recomputed from the ledger's order rows, never added
  up incrementally, so settling a day twice changes nothing.
* A day is settled only when every order sent that day is in the broker's
  final report and its trades add up. Anything unclear (missing or
  contradictory report rows, changed ledger rows, short inventory) freezes the
  intent and tells the owner on LINE. Nothing is guessed.

Public logs get counts only; details go to the owner's LINE.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import date, datetime, time as clock_time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from app.providers import yuanta_spark_orders as so
from app.trading import live_ledger as ledger
from app.trading.live_exposure import MAX_HOLDING_COST, MORE_BOUGHT, total
from app.trading.live_release import read_freed
from app.trading.order_intents import BUY_RULE_SESSION_DAY, BUY_RULE_UNTIL_FILLED, gain_target
from app.trading.sizing import on_tick_grid
from app.services.freshness import TAIPEI

LOG = logging.getLogger(__name__)
LOT = 1000
OPEN = clock_time(9, 0)
LAST_SEND = clock_time(13, 20)
CANCEL_END = so.TRADING_WINDOW[1]  # The provider's own end (13:25); cancels only.
CLOSE_OUT = clock_time(13, 31)
SETTLE_FROM = clock_time(13, 40)   # Reports read from here on may settle the day.
SETTLE_BY = clock_time(14, 15)     # Still unsettled then: freeze, never guess.
REPORT_EVERY = 20.0            # seconds between order/trade report reads
LEASE_KEY = "trade:executor"
LEASE_SECONDS = 120
CONFIRMED = frozenset({"regular_qty_unit_lots"})  # Yuanta sample: APCode 0 OrderQty in lots.
DAY_LIMIT_CODES = ("over_orders_per_day", "over_notional_per_day")  # Tomorrow is a new day.
FINAL = frozenset(ledger.FINAL_STATES)
CANCEL_TRIES = 3               # Per order and run. Cancelling again is harmless; a missed cancel is not.
NOTICE_RETRY = (0, 15, 30, 60, 120, 300)  # Seconds before the next try of a LINE notice that failed.
RECORD_WAITS = (0.5, 2)        # Seconds between tries to store the broker's answer.
NOTICE_PAUSE = 15              # Seconds without any push after a failed one.
CANCEL_LIMITS = so.POSITION_ONLY   # Cancels add no shares or money; validate() still wants limits.
LIMIT_SKIP_CODES = DAY_LIMIT_CODES + ("over_shares_per_order", "over_notional_per_order")


@dataclass
class Counters:
    sent: int = 0
    accepted: int = 0
    rejected: int = 0
    unknown: int = 0
    frozen: int = 0
    closed_days: int = 0
    notices_sent: int = 0
    halted: int = 0
    rebuy_checks: set = field(default_factory=set)   # live_rebuy_check codes seen this run.
    basket_shapes: set = field(default_factory=set)  # How the report's BasketNo relates to ours (no values).


from app.trading import live_matching, live_rebuy_check
from app.trading.live_common import Halt  # noqa: F401  (re-exported: old import path)
from app.trading.live_settlement import SettlementMixin
from app.trading.live_reconciliation import (  # noqa: F401  (re-exported: old import paths)
    ORDER_NO,
    SETTLE_STABLE,
    TERMINAL_STATUS,
    ReconciliationMixin,
)
from app.trading.live_matching import ODD_APCODES  # noqa: F401  (re-exported: old import path)
from app.trading.live_calculations import (  # noqa: F401  (re-exported: old import paths)
    _dec,
    _int,
    _yuanta_date,
    _trade_day,
    MARKETS,
    basket_matches,
    basket_shape,
    market_ok,
    money,
    position,
    NOT_SENT_CODES,
    reached_broker,
    position_problem,
    buy_stop,
    buy_rule,
    buy_left,
)


class Executor(ReconciliationMixin, SettlementMixin):
    def __init__(self, broker, *, env=None, is_session=None, notify_send=None, lease=None, clock=None,
                 max_holding=MAX_HOLDING_COST):
        env = os.environ if env is None else env
        self.broker = broker
        self.key = env.get("TRADE_SIGNING_KEY", "")
        ledger.use_key(self.key)
        self.owner = env.get("TRADE_OWNER_LINE_ID", "").strip()
        # Limits are read once; a missing or bad one stops only new orders of that side (each pass
        # says so on LINE once a day), never cancels, reports, settlement or the other side.
        try:
            self.buy_limits, self.buy_limit_error = so.OrderLimits.required_from_env(env), ""
        except so.OrderRejected as exc:
            self.buy_limits, self.buy_limit_error = None, exc.code
        try:
            self.sell_mode, self.sell_limits = so.sell_limits_from_env(env)
            self.sell_limit_error = ""
        except so.OrderRejected as exc:
            self.sell_mode, self.sell_limits, self.sell_limit_error = "", None, exc.code
        self.is_session = is_session            # day -> True/False/None
        self.notify_send = notify_send          # (owner, text, key) -> None, raises on failure
        self.lease = lease                      # (acquire, renew) or None for the database lease
        self.clock = clock                      # () -> aware datetime, for the last pre-send check (tests)
        self.max_holding = max_holding          # The owner's cap on the system's total holding cost.
        self._buys = []                         # This pass's buys, run after every cancel and sell.
        self._lots = {}                         # (day, symbol) -> (position detail, stock summary)
        self._rebuy = {}                        # (day, intent id) -> live_rebuy_check verdict
        self._answers = {}                      # request_id -> (order, notice, values) not stored yet
        self.retry_wait = time.sleep
        self.counters = Counters()
        self._last_report = None
        self._report = None
        self._seen = {}                         # request_id -> settled-consistent in the latest report
        self._settle_read = {}                  # request_id -> (filled, status) in the previous post-13:40 report
        self._settle_ok = {}                    # request_id -> final for settlement
        self._bands = {}
        self._owner_token = None
        self._cancel_tries = {}                 # request_id -> (tries, report read before the last try)
        self._notice_tries = {}                 # event_id -> (failures, earliest next try, epoch seconds)
        self._notices_after = 0.0               # No LINE push before this time (after a failed one).
        self._now = None                        # This pass's time (epoch seconds), for the notice retries.
        from app.trading.live_entry_gate import enforce_setting
        self.entry_enforced, self.entry_setting_valid = enforce_setting(env)
        self._entry_gate = None                 # This pass's verdict, decided at the first buy.
        self.entry_risk = {"status": "not_evaluated", "enforced": self.entry_enforced,  # Codes only
                           "setting_valid": self.entry_setting_valid}                # (spark-live result).

    # -- helpers ---------------------------------------------------------
    def hold_lease(self):
        from app.db import acquire_lease, renew_lease
        acquire, renew = self.lease or (acquire_lease, renew_lease)
        if self._owner_token and renew(LEASE_KEY, self._owner_token, LEASE_SECONDS):
            return
        if self._owner_token:
            raise Halt("lease_lost")
        self._owner_token = acquire(LEASE_KEY, LEASE_SECONDS)
        if not self._owner_token:
            raise Halt("lease_busy")

    def release(self):
        from app.db import release_lease
        if self._owner_token:
            release_lease(LEASE_KEY, self._owner_token)
            self._owner_token = None

    def production(self):
        """True only for a broker session logged in to Yuanta's production environment."""
        settings = getattr(self.broker, "settings", None)
        return str(getattr(settings, "environment", "") or "").strip().upper() == "PROD"

    def limits_notice(self, side, code, today):
        """Once a day for the account: new orders of this side are off because of the limits."""
        if not self.owner:
            return
        text = {"limits_not_set": "下單額度（SPARK_MAX_*）沒有全部設定",
                "invalid_limit": "下單額度設定格式錯誤",
                "sell_limits_incomplete": "賣出額度（SPARK_MAX_SELL_*）只設定了一部分"}.get(code, "下單額度設定有問題")
        word = "買單" if side == "buy" else "賣單"
        ledger.notify(f"limits:{side}:{today.isoformat()}", self.owner,
                      f"{text}，今天不送新的{word}。撤單、對帳與其他委託照常運作。請補齊設定。")

    def kill_switch_on(self):
        """True when new orders must not be sent (switch set, or unreadable)."""
        from app.db import get
        try:
            return bool(get("trade:kill", False))
        except Exception:
            return True

    def entry_blocked(self, today):
        """True when the owner's entry-risk rules pause new buys (see live_entry_gate).
        Decided once per pass; never raises: any failure blocks buys and nothing else."""
        if self._entry_gate is None:
            from app.trading.live_entry_gate import blocked_text, gate
            try:
                verdict = gate(self.verified(), self.owner, today, self.key)
            except Exception:  # Includes Halt from an unreadable ledger: buys stop, the pass goes on.
                verdict = {"blocked": True, "reasons": ["unavailable"]}
            enforced = self.entry_enforced
            self._entry_gate = verdict["blocked"] and enforced
            self.entry_risk = {"status": "blocked" if self._entry_gate else "allowed", "enforced": enforced,
                               "setting_valid": self.entry_setting_valid, "would_block": verdict["blocked"],
                               "reasons": list(verdict["reasons"]),
                               "frozen_open_orders": verdict.get("frozen_open_orders")}
            if self._entry_gate and self.owner:
                try:
                    ledger.notify(f"entry_risk:{'+'.join(verdict['reasons'])}:{today.isoformat()}", self.owner,
                                  blocked_text(verdict["reasons"]))
                except Exception:
                    pass  # The pause holds either way; a failed notice must not stop sells or cancels.
        return self._entry_gate

    def notice(self, row, event, text):
        ledger.notify(event, row.owner, text)

    def freeze(self, row, code, text):
        if row is None:
            return
        fresh = ledger.get_intent(row.id) or row
        if ledger.move_intent(fresh, state="frozen", reason=code, notice=(
                f"{fresh.id}:frozen",
                f"下單 {fresh.id[:8]} 已暫停：{text}。請到元大 App 確認委託與庫存，系統不會再自動處理這筆。")):
            self.counters.frozen += 1

    def previous_session(self, day):
        probe = day
        for _ in range(20):
            probe -= timedelta(days=1)
            state = self.is_session(probe)
            if state is True:
                return probe
            if state is None:
                return None
        return None

    def band(self, symbol, market, today):
        """Today's limit-down/limit-up from the broker's own snapshot, cached per day."""
        cache_key = (symbol, today)
        if cache_key not in self._bands:
            quotes, _ = self.broker.watchlist([f"{symbol}.{market}"])
            snap = quotes.get(f"{symbol}.{market}") or {}
            up, down = _dec(snap.get("limit_up")), _dec(snap.get("limit_down"))
            if not up or not down or not Decimal("0") < down < up:
                return None
            self._bands[cache_key] = so.PriceBand(symbol=symbol, day=today, down=down, up=up)
        return self._bands[cache_key]

    @staticmethod
    def verified():
        """(intents by id, orders) from one manifest-checked read; Halt when anything is off."""
        problem, intents, orders = ledger.snapshot()
        if problem:
            raise Halt("ledger_" + problem)
        return intents, orders

    def orders_for(self, intent_id):
        return [o for o in self.verified()[1] if o.intent_id == intent_id]

    def orders_on(self, day):
        return [o for o in self.verified()[1] if o.trade_date == day]

    def intent(self, intent_id):
        return self.verified()[0].get(intent_id)

    def live_rows(self):
        rows = [r for r in self.verified()[0].values() if r.state in ledger.LIVE_STATES]
        return sorted(rows, key=lambda r: r.created_at)

    def usage(self, today, orders=None, side="buy"):
        """Today's usage of one side, all orders of the account, from one authenticated snapshot
        (a hidden or changed row stops sending). Buys and sells never offset each other."""
        rows = self.verified()[1] if orders is None else orders
        day = today.isoformat()
        mine = [o for o in rows if o.trade_date == day and o.side == side and reached_broker(o)]
        return so.DayUsage(orders=len(mine),
                           notional=sum((Decimal(o.price) * o.shares for o in mine), Decimal("0")))

    def usage_before(self, order, today, orders=None):
        """Today's usage of the order's side not counting this (just reserved) order, one authenticated read."""
        orders = self.verified()[1] if orders is None else orders
        usage = self.usage(today, orders, order.side)
        order = next((o for o in orders if o.request_id == order.request_id), None)
        if order is None:
            raise Halt("reservation_missing")
        return so.DayUsage(orders=max(0, usage.orders - 1),
                           notional=max(Decimal("0"), usage.notional - Decimal(order.price) * order.shares))

    @staticmethod
    def market_of(intent):
        return "TWO" if intent.get("market") == "TWO" else "TW"

    def trusted(self, row):
        """Signature, owner and row MAC all check out (else the intent is frozen)."""
        if not self.key or not ledger.verify(self.key, row):
            self.freeze(row, "bad_signature", "授權簽章不符")
            return False
        if not ledger.intact(row):
            self.freeze(row, "ledger_changed", "下單紀錄被改動過")
            return False
        if row.owner != self.owner:
            self.freeze(row, "wrong_owner", "不是設定的帳號")
            return False
        intents, every = self.verified()
        if row.id not in intents or intents[row.id].version != row.version:
            return False  # Moved since it was read (LINE cancel, another executor): read again next pass.
        orders = [o for o in every if o.intent_id == row.id]
        if any(not ledger.intact(o) for o in orders):
            self.freeze(row, "ledger_changed", "委託紀錄被改動過")
            return False
        ids = ledger.order_ids(row)
        if ids is None or sorted(ids) != sorted(o.request_id for o in orders):
            self.freeze(row, "ledger_changed", "委託紀錄缺少或多出")
            return False
        # Days already settled must still add up to the totals the intent recorded then.
        settled = [o for o in orders if o.trade_date <= (row.reconciled_through or "")]
        if any(o.state not in ("closed", "rejected") for o in settled) or \
                position(settled) != (row.bought, _dec(row.cost), row.sold):
            self.freeze(row, "ledger_changed", "已結算的委託與紀錄對不起來")
            return False
        return True

    # -- main entry --------------------------------------------------------
    def step(self, now, monotonic):
        """One pass. Call every few seconds while the session is logged in."""
        local = now.astimezone(TAIPEI)
        self._now = local.timestamp()
        today = local.date()
        if self.is_session(today) is not True:
            return
        if not self.production():
            # Every ledger intent is signed for PROD: a test (UAT) login never reads, moves or
            # sends anything of it. jobs/spark_live.py does not even build an executor then.
            self.counters.halted += 1
            return
        problem = ledger.manifest_problem()
        if not problem and not ledger.live_intents():
            self.flush_notices()
            # Idle passes do not renew the lease: give it back, so an order confirmed later in this
            # run takes a new one instead of failing with lease_lost.
            self.release()
            return
        for request_id in list(self._answers):  # Before anything reads or sends on the old state.
            if not self.store_answer(request_id):
                raise Halt("answer_not_stored")
        self.hold_lease()
        if problem:  # A row was deleted or put back: trust nothing, send nothing, tell the owner once a day.
            self.counters.halted += 1
            if self.owner:
                ledger.notify(f"manifest:{today.isoformat()}", self.owner,
                              "下單紀錄被改動或缺少，系統已停止所有自動下單。請到元大 App 確認委託與庫存，並通知維護。")
            self.flush_notices()
            return
        if self._last_report is None or monotonic - self._last_report >= REPORT_EVERY:
            try:
                self.refresh(today, monotonic, local)
            except Exception:
                # The session usually ends here, and the next one may fail the same way: what does not
                # need a report (an order the owner took back, an unclear send) must not wait for one.
                self.without_report(local, today)
                raise
            self.tell_orphans(today)
        self._entry_gate = None  # Decided again at this pass's first buy (after reconciliation).
        window = OPEN <= local.time() < LAST_SEND
        # Re-read after reconciliation: freezes take effect now. Cancels first: a query that fails
        # for another order ends the session, and must not keep an order the owner took back alive.
        self._buys = []  # Filled by act(): every sell goes first, then the buys, for the same reason.
        checked = False
        for row in sorted(self.live_rows(), key=lambda r: r.state != "cancel_requested"):
            if row.state != "cancel_requested" and not checked:
                checked = True
                if window:
                    self.check_rebuys(today)
            try:
                self.act(row, local, today, window)
            except so.OrderRejected as exc:
                self.freeze(row, "rejected_" + exc.code, f"檢查未通過（{exc.code}）")
        for intent_id, intent, rule in self._buys:
            row = self.intent(intent_id)  # Sells of other orders ran since: read it again.
            if row is None or row.state not in ("armed", "active", "holding") or not self.trusted(row):
                continue
            try:
                self.buy(row, intent, local, rule)
            except so.OrderRejected as exc:
                self.freeze(row, "rejected_" + exc.code, f"檢查未通過（{exc.code}）")
        if local.time() >= SETTLE_FROM:
            self.close_day(today, late=local.time() >= SETTLE_BY)
        self.flush_notices()

    def without_report(self, local, today):
        """After a failed report: say unclear sends and try each cancel not tried before."""
        try:
            self.tell_orphans(today)
            for row in self.live_rows():
                if row.state == "cancel_requested":
                    self.act(row, local, today, window=False)
            self.flush_notices()
        except Exception:
            pass  # The report's own failure is the one to raise.

    def refresh(self, today, monotonic, local=None):
        self._report = self.broker.order_trade_report()
        self._last_report = monotonic
        self.reconcile(today, settling=local is not None and local.time() >= SETTLE_FROM, local=local)

    # -- per intent --------------------------------------------------------
    def act(self, row, local, today, window):
        if not self.trusted(row):
            return
        intent = json.loads(row.payload)
        session = date.fromisoformat(intent["session"])
        if row.state == "cancel_requested":
            self.cancel(row, local)  # Taking orders back never depends on the buy rule.
            return
        rule = buy_rule(row, intent)
        if rule is None:
            self.freeze(row, "unknown_buy_rule", "買進規則無法辨識")
            return
        if (row.state == "armed" and session < today and intent.get("buy_waits") is True
                and rule == BUY_RULE_UNTIL_FILLED):
            # Confirmed as "wait until the price is in range, every session": a first session the
            # executor did not run on changes nothing. It goes on like any other waiting order.
            if not ledger.move_intent(row, state="active"):
                return
        if row.state == "armed" and session < today:
            ledger.move_intent(row, state="expired", reason="session_passed", notice=(
                f"{row.id}:expired", f"下單 {row.id[:8]}（{intent['symbol']}）的買進日 {session} 已過，沒有送單。"))
            return
        if session == today and row.state == "armed":
            if window:
                self._buys.append((row.id, intent, rule))
            return
        if row.state in ("active", "holding") and session <= today:
            if session < today:
                prev = self.previous_session(today)
                # A missed close matters only when an order went out since the last settled day:
                # an order still waiting for its price has nothing to reconcile and keeps waiting.
                sent = rule != BUY_RULE_UNTIL_FILLED or any(
                    o.trade_date > (row.reconciled_through or "") and o.trade_date < today.isoformat()
                    and reached_broker(o) for o in self.orders_for(row.id))
                if prev is None or (sent and row.reconciled_through < prev.isoformat()):
                    self.freeze(row, "missed_close", f"{prev or '前一交易日'} 收盤後沒有完成對帳")
                    return
                if rule == BUY_RULE_SESSION_DAY and row.state == "active":
                    # Confirmed under the session-only rule and nothing bought (it may have been
                    # settled as "active" by a newer executor): end it, send nothing.
                    ledger.move_intent(row, state="done", reason="not_filled", notice=(
                        f"{row.id}:legacy_end",
                        f"{intent['symbol']} 買單在買進日 {session} 沒有成交；這筆是系統更新前建立的委託，"
                        "沒有記錄續掛規則，所以不續掛，已結束。需要的話請重新下單。"))
                    return
            if not window:
                return
            if row.state == "holding" and session < today:
                self.sell(row, intent, local)
                try:
                    row = self.intent(row.id)  # The sell may have moved it (sold out, frozen).
                except Halt:
                    return
                if row is None or row.state not in ("active", "holding") or not self.trusted(row):
                    return
            # Unfilled buy shares are placed again every session until bought in full or cancelled
            # (orders confirmed under the session-only rule: on their session only, see buy_left).
            self._buys.append((row.id, intent, rule))

    def buy(self, row, intent, local, rule):
        today = local.date()
        orders = self.orders_for(row.id)
        existing = {o.board for o in orders if o.side == "buy" and o.trade_date == today.isoformat()}
        left = buy_left(intent, orders, rule, today)
        todo = [{"board": board, "shares": shares} for board, shares in left.items()
                if shares > 0 and board not in existing]
        if not todo or self.kill_switch_on() or row.reason == live_rebuy_check.HELD:
            return
        # Answered in this day's check_rebuys, before any sell went out.
        doubt = self.rebuy_problem(row.id, intent, orders, today)
        if doubt == "bought_more":  # Certain enough to stop for good: later sells would hide it again.
            ledger.move_intent(row, reason=live_rebuy_check.HELD, notice=(
                f"{row.id}:rebuy_held", f"{intent['symbol']} 不再續掛買單：{live_rebuy_check.TEXT[doubt]}。"
                f"請到元大 App 確認實際股數，多出的股數系統不會幫你賣。還要買的話，請傳「取消 {row.id[:8]}」後重新下單。"))
            return
        if doubt:
            # Nothing frozen: sells and cancels go on, and tomorrow it is checked again.
            self.notice(row, f"{row.id}:rebuy:{today.isoformat()}",
                        f"{intent['symbol']} 今天先不續掛買單：{live_rebuy_check.TEXT[doubt]}。為了避免重複買進，"
                        f"請到元大 App 確認。確定沒買到還要買的話，請傳「取消 {row.id[:8]}」後重新下單。")
            return
        if self.buy_limits is None:  # No limit, no buying (owner, 2026-12-18); nothing frozen.
            self.limits_notice("buy", self.buy_limit_error, today)
            if row.state == "armed":
                ledger.move_intent(row, state="active")  # Started: the buy rule decides what follows.
            return
        if self.entry_blocked(today):
            # Paused by the entry-risk rules: same as a used-up quota, the buy rule decides
            # whether it is placed again on a later session. Sells and cancels are not affected.
            if row.state == "armed":
                ledger.move_intent(row, state="active")
            return
        band = self.band(intent["symbol"], self.market_of(intent), today)
        if band is None:
            self.freeze(row, "no_band", "讀不到今日漲跌停")
            return
        instrument = so.Instrument(intent["symbol"], intent["kind"])
        price = Decimal(intent["buy_price"])
        if not (band.down <= price <= band.up):
            if row.state == "armed":
                ledger.move_intent(row, state="active")  # Started: later sessions keep trying.
            self.notice(row, f"{row.id}:buyband:{today.isoformat()}",
                        f"{intent['symbol']} 買進價 {money(price)} 不在今日漲跌停 {money(band.down)}～{money(band.up)} 之間，今天不掛買單。")
            return  # A later session may bring the price back into range.
        crossed = [leg for leg in todo if self.crossing(intent["symbol"], leg["board"], "buy", price, today)]
        if crossed:
            # A sell at or below this price is resting today (e.g. a gain target under the buy price
            # after a low fill): the account would trade with itself. Hold those legs back; a later
            # pass places them once that sell is filled or gone (until 13:20).
            todo = [leg for leg in todo if leg not in crossed]
            self.notice(row, f"{row.id}:cross_buy:{today.isoformat()}",
                        f"{intent['symbol']} 今天已有 {money(price)} 以下的賣單，為避免自己的買單和賣單互相成交，"
                        f"{'、'.join('整股' if leg['board'] == 'regular' else '零股' for leg in crossed)}買單先不掛，"
                        "等那筆賣單成交或撤銷後再掛（最晚 13:20）。")
            if not todo:
                if row.state == "armed":
                    ledger.move_intent(row, state="active")
                return
        def checked(usage):
            """Every leg validated before any is sent; usage grows leg by leg."""
            requests = []
            for leg in todo:
                request = so.OrderRequest(action="new", symbol=intent["symbol"], side="buy", board=leg["board"],
                                          shares=int(leg["shares"]), price=price, request_id=so.new_request_id())
                so.validate(request, limits=self.buy_limits, band=band, usage=usage, now=local, account="S" + "0" * 11,
                            instrument=instrument, trading_day=True, production=True, confirmed=CONFIRMED)
                usage = so.DayUsage(orders=usage.orders + 1, notional=usage.notional + price * request.shares)
                requests.append(request)
            return requests

        try:
            requests = checked(self.usage(today))
        except so.OrderRejected as exc:
            if exc.code not in LIMIT_SKIP_CODES:
                raise
            # Over a buy limit (today's quota used, or this order bigger than a per-order limit):
            # skip the buy today and say so. Never freeze for it: the intent may hold shares that
            # still have to be sold, and frozen is final.
            if row.state == "armed":
                ledger.move_intent(row, state="active")
            word = "今天的買進額度已用完" if exc.code in DAY_LIMIT_CODES else f"買單超過單筆額度（{exc.code}）"
            self.notice(row, f"{row.id}:buylimit:{today.isoformat()}",
                        f"{intent['symbol']} {word}，這筆今天不掛買單，"
                        + ("下個交易日再掛。" if rule == BUY_RULE_UNTIL_FILLED else "這筆只在今天買進，收盤後結束。"))
            return
        over = self.over_holding_cap(sum((r.price * r.shares for r in requests), Decimal("0")), today)
        if over is not None:
            # Same as a used-up quota: nothing frozen, tried again on every pass and session.
            if row.state == "armed":
                ledger.move_intent(row, state="active")
            # Shares sold in the App are not seen here: say how to give their room back.
            self.notice(row, f"{row.id}:holdcap:{today.isoformat()}",
                        f"{intent['symbol']} 買單先不掛：系統持倉加未成交買單已有 {money(over.quantize(Decimal('1')))} 元，"
                        f"加上這筆會超過總持倉成本上限 {money(self.max_holding)} 元。賣單和撤單照常，"
                        + ("賣出後有空間會自動再掛。" if rule == BUY_RULE_UNTIL_FILLED else "這筆只在今天買進，收盤後結束。")
                        + "已停掉的舊單也會占用，傳「交易狀態」可以查看和釋放。")
            return
        if row.state == "armed" and not ledger.move_intent(row, state="active"):
            return  # Someone else moved it; the next pass rereads.
        for request in requests:
            if not self.send(row, request, instrument, self.buy_limits, today, allowed=("active", "holding")):
                break

    def check_rebuys(self, today):
        """Judge every unfilled buy of an earlier day before the day's first sell: once a sell is out
        it may take shares of that day before any report says so."""
        for row in self.live_rows():
            orders = self.orders_for(row.id)
            if row.state in ("active", "holding") and row.reason != live_rebuy_check.HELD and \
                    live_rebuy_check.unproven(orders, today.isoformat()) and self.trusted(row):
                intent = json.loads(row.payload)
                if buy_rule(row, intent) == BUY_RULE_UNTIL_FILLED:
                    self.rebuy_problem(row.id, intent, orders, today)

    def rebuy_problem(self, intent_id, intent, orders, today):
        """Why unfilled shares of an earlier session must not be bought again today, or '' (see
        live_rebuy_check). The broker's replies are read once per stock and day, and judged once."""
        from app.db import budget_used, reserve_budget
        day, symbol = today.isoformat(), intent["symbol"]
        open_buys = live_rebuy_check.unproven(orders, day)
        if any(o.code == MORE_BOUGHT for o in orders):
            for o in open_buys:   # A crash came between the legs: all of them use the holding cap.
                ledger.move_order(o, code=MORE_BOUGHT)
            return "bought_more"
        if not open_buys:
            return ""
        if (day, intent_id) in self._rebuy:
            return self._rebuy[(day, intent_id)]
        if (day, symbol) not in self._lots:
            failed = live_rebuy_check.failure_key(day)
            if budget_used(failed) >= live_rebuy_check.FAILURES_PER_DAY:
                return self.count_rebuy("unreadable")
            try:
                self._lots[(day, symbol)] = (
                    self.broker.unrealized_detail(f"{symbol}.{self.market_of(intent)}"), self.broker.store_summary())
            except Exception:
                reserve_budget(failed, live_rebuy_check.FAILURES_PER_DAY)
                raise  # The session is gone; the next run tries once more, then holds the buy.
        self._rebuy[(day, intent_id)] = code = self.count_rebuy(live_rebuy_check.problem(
            *self._lots[(day, symbol)], symbol, open_buys[0].trade_date, self.verified()[1]))
        stored = {"": live_rebuy_check.CHECKED, "bought_more": MORE_BOUGHT}.get(code)
        if stored:   # Later sells must not raise the question again, nor hide the answer.
            for o in open_buys:
                if not ledger.move_order(o, code=stored):
                    self._rebuy.pop((day, intent_id))
                    return "unreadable"
        return code

    def count_rebuy(self, code):
        self.counters.rebuy_checks.add(code or "ok")
        return code

    def over_holding_cap(self, adding, today):
        """The cost already at risk when adding this buy would pass the cap, else None."""
        now = self.at_risk(*self.verified())
        return now if now + adding > self.max_holding else None

    def at_risk(self, intents, orders):
        """The system's holding cost, without the ended orders the owner confirmed as gone."""
        return total(intents, orders, read_freed(self.key, intents, orders))

    def sell(self, row, intent, local):
        today = local.date()
        today_iso = today.isoformat()
        orders = [o for o in self.verified()[1] if o.intent_id == row.id]  # Authenticated, one read.
        bought, cost, sold = position(orders)
        problem = position_problem(intent, bought, sold)
        if problem:
            self.freeze(row, "position_" + problem, f"持股數字異常（買進 {bought}、賣出 {sold}）")
            return
        if any(o.side == "sell" and o.trade_date == today_iso for o in orders):
            return  # At most one sell per leg per day; already placed today.
        remaining = bought - sold
        if remaining == 0:
            return  # Nothing to sell; whether the intent is finished is decided at the close (settle).
        if self.kill_switch_on():
            return
        if self.sell_limits is None:  # Partly set or bad sell limits: no new sells, nothing frozen.
            self.limits_notice("sell", self.sell_limit_error, today)
            return
        store = self.holding(intent["symbol"])
        if store is None:
            self.freeze(row, "no_inventory", "庫存查不到這檔股票")
            return
        tradable, odd_tradable, lot = store
        if lot != LOT:
            self.freeze(row, "lot_size", f"交易單位不是 1000 股（{lot}）")
            return
        # Shares every intent on this symbol still has to place today share one inventory.
        need, need_odd, sharing = self.unplaced_needs(intent["symbol"], today_iso)
        if tradable < need or odd_tradable < need_odd:
            for other in sharing:  # Every intent on this symbol stops: none of them may take the others' shares.
                self.freeze(other, "inventory_short", f"可賣股數 {tradable} 少於待賣 {need}")
            return
        band = self.band(intent["symbol"], self.market_of(intent), today)
        if band is None:
            self.freeze(row, "no_band", "讀不到今日漲跌停")
            return
        target = self.sell_target(intent, bought, cost, today)
        if target is None:
            self.freeze(row, "bad_cost", "成交均價無法確認")
            return
        if target > band.up:
            self.notice(row, f"{row.id}:above:{today_iso}",
                        f"{intent['symbol']} 賣出目標 {money(target)} 高於今日漲停 {money(band.up)}，今天不掛賣單。")
            return
        price = max(target, band.down)
        instrument = so.Instrument(intent["symbol"], intent["kind"])
        if not on_tick_grid(price, instrument.kind, today):
            self.freeze(row, "off_tick", "賣出價不在升降單位上")
            return
        parts = []
        whole = remaining // LOT * LOT
        if whole:
            parts.append(("regular", whole))
        if remaining - whole:
            parts.append(("odd", remaining - whole))
        if any(self.crossing(intent["symbol"], board, "sell", price, today) for board, _ in parts):
            # Another order's buy at or above this price is resting today: no self-trade. The whole
            # sell waits (all boards, so a day never ends with one board placed and the other
            # skipped); a later pass places it once that buy is filled or gone (until 13:20).
            self.notice(row, f"{row.id}:cross_sell:{today_iso}",
                        f"{intent['symbol']} 今天已有 {money(price)} 以上的買單，為避免自己的買單和賣單互相成交，"
                        "賣單先不掛，等那筆買單成交或撤銷後再掛（最晚 13:20）。")
            return
        requests = []
        usage = self.usage(today, side="sell")
        try:
            for board, shares in parts:  # Every part checked against the sell limits before any is sent.
                request = so.OrderRequest(action="new", symbol=intent["symbol"], side="sell", board=board,
                                          shares=shares, price=price, request_id=so.new_request_id())
                so.validate(request, limits=self.sell_limits, band=band, usage=usage, now=local,
                            account="S" + "0" * 11, instrument=instrument, trading_day=True,
                            production=True, confirmed=CONFIRMED)
                usage = so.DayUsage(orders=usage.orders + 1, notional=usage.notional + price * shares)
                requests.append(request)
        except so.OrderRejected as exc:
            if exc.code not in LIMIT_SKIP_CODES:
                raise
            # Over a sell limit the owner set: skip the day and say so; the holding stays and is
            # placed again on a later session (freezing would stop the selling for good).
            self.notice(row, f"{row.id}:selllimit:{today_iso}",
                        f"{intent['symbol']} 賣單 {remaining} 股 @ {money(price)} 超過賣出額度（{exc.code}），今天不掛賣單。")
            return
        for request in requests:
            if not self.send(row, request, instrument, self.sell_limits, today, allowed=("holding",)):
                break

    def crossing(self, symbol, board, side, price, today):
        """True when one of our orders on the other side (same symbol and board, today, maybe still
        resting) would trade with an order at `price`. Unclear rows count as resting."""
        for o in self.orders_on(today.isoformat()):
            if o.symbol != symbol or o.board != board or o.side == side or o.state == "rejected":
                continue
            if o.report_status in TERMINAL_STATUS or o.filled >= o.shares:
                continue
            other = Decimal(o.price)
            if (side == "buy" and other <= price) or (side == "sell" and other >= price):
                return True
        return False

    def unplaced_needs(self, symbol, today_iso):
        """Shares (and their odd-lot part) that holding intents on symbol have not placed today, and those intents."""
        need = need_odd = 0
        sharing = []
        for other in self.live_rows():
            if other.state != "holding" or json.loads(other.payload)["symbol"] != symbol:
                continue
            orders = self.orders_for(other.id)
            if any(o.side == "sell" and o.trade_date == today_iso for o in orders):
                continue  # Placed already: the broker's tradable count no longer includes them.
            bought, _, sold = position(orders)
            left = max(0, bought - sold)
            need += left
            need_odd += left % LOT
            sharing.append(other)
        return need, need_odd, sharing

    def sell_target(self, intent, bought, cost, today):
        """The lower of the two confirmed targets (either may be absent); None when it cannot be known."""
        target = None if intent["sell_price"] is None else Decimal(intent["sell_price"])
        pct = intent.get("sell_gain_pct")
        if pct:
            if bought <= 0 or cost <= 0:
                return None
            vwap = cost / bought
            gain = gain_target(vwap, Decimal(pct), intent["kind"], today)
            target = gain if target is None else min(target, gain)
        return target

    def holding(self, symbol):
        summary = self.broker.store_summary() or {}
        tradable = odd = 0
        lot, seen = None, False
        for item in summary.get("StkStoreList") or []:
            if str(item.get("StkCode", "")).strip() != symbol or _int(item.get("TradeKind")) != 0:
                continue
            seen = True
            tradable += max(0, _int(item.get("TradingQty")) or 0)
            odd += max(0, _int(item.get("OddTradingQty")) or 0)
            lot = _int(item.get("LotSize"))
        return (tradable, odd, lot) if seen else None

    def send(self, row, request, instrument, limits, today, *, allowed):
        """Reserve, re-check, send. Returns False when sending must stop for this intent."""
        self.hold_lease()
        fresh = self.intent(row.id)
        if fresh is None or fresh.state not in allowed or not ledger.intact(fresh) or self.kill_switch_on():
            self.counters.halted += 1
            return False  # Cancelled, frozen or switched off since the check: send nothing more.
        fence = (LEASE_KEY, self._owner_token, LEASE_SECONDS) if self.lease is None else None
        reserved = ledger.reserve_order(fresh, request.request_id, request.side, request.board, today.isoformat(),
                                        request.symbol, request.shares, request.price, states=allowed, fence=fence)
        if reserved == "exists":
            return True  # This leg already has an order today.
        if reserved != "ok":
            self.counters.halted += 1
            return False  # The intent or the lease changed under us: send nothing.
        row.version, row.orders, row.mac = fresh.version, fresh.orders, fresh.mac
        try:
            order = next(o for o in self.orders_for(row.id) if o.request_id == request.request_id)
            sent_usage = self.usage_before(order, today)
        except Halt:
            raise
        except Exception:  # E.g. a database error after the reservation: nothing was sent.
            self.unreserve(row.id, request.request_id)
            return False

        def still_allowed():
            """Last check, called by the provider right before the SDK call (after any waiting)."""
            try:
                self.hold_lease()
            except Halt:
                return False
            try:
                intents, orders = self.verified()  # Every row re-authenticated, in one read.
            except Halt:
                return False
            latest = intents.get(row.id)
            when = datetime.now(TAIPEI).time() if self.clock is None else self.clock().astimezone(TAIPEI).time()
            if not (latest is not None and latest.state in allowed
                    and not self.kill_switch_on() and OPEN <= when < LAST_SEND):
                return False
            mine = next((o for o in orders if o.request_id == request.request_id), None)
            if mine is None or mine.state != "submitting" or (mine.intent_id, mine.side, mine.board, mine.symbol,
                                                              mine.shares, mine.price) != (
                    row.id, request.side, request.board, request.symbol, request.shares, f"{request.price:.2f}"):
                return False  # The exact reservation must be there.
            if self.usage_before(order, today, orders) != sent_usage:
                return False  # Today's usage of this side changed since it was checked.
            if request.side == "buy":  # The reservation itself is already counted in the total.
                mine = [o for o in orders if o.intent_id == row.id and o.side == "buy" and o.board == request.board]
                leg = sum(int(x["shares"]) for x in json.loads(latest.payload)["legs"] if x["board"] == request.board)
                if sum(o.filled if o.state in ("closed", "rejected") else o.shares for o in mine) > leg:
                    return False  # More than the owner confirmed.
                return self.at_risk(intents, orders) <= self.max_holding
            # Sell: re-derive what may be sold, and the lowest price, from the same snapshot.
            own = [o for o in orders if o.intent_id == row.id]
            bought, cost, sold = position(own)
            if position_problem(json.loads(latest.payload), bought, sold):
                return False
            placed = sum(o.shares for o in own if o.side == "sell" and o.trade_date == today.isoformat()
                         and o.state != "rejected")
            target = self.sell_target(json.loads(latest.payload), bought, cost, today)
            return target is not None and placed <= bought - sold and request.price >= target

        try:
            market = self.market_of(json.loads(row.payload))
            outcome = self.broker.place_stock_order(request, limits=limits, usage=sent_usage,
                                                    instrument=instrument, trading_day=True, market=market,
                                                    confirmed=CONFIRMED, guard=still_allowed)
        except so.OrderHalted:
            self.record(order, None, state="rejected", code="halted")
            self.counters.halted += 1
            return False
        except so.OrderRejected as exc:
            self.record(order, (f"{order.request_id}:pre", row.owner, f"{request.symbol} {self.word(request)} "
                                f"送出前檢查未通過（{exc.code}），沒有送出。"), state="rejected", code="pre_" + exc.code)
            self.counters.rejected += 1
            return False
        except PermissionError:
            self.record(order, (f"{order.request_id}:off", row.owner, f"{request.symbol} {self.word(request)} "
                                "沒有送出：正式下單開關未開。"), state="rejected", code="orders_disabled")
            self.counters.rejected += 1
            return False
        except Exception:  # The SDK may have sent it: unknown, reconcile from the report.
            outcome = type("O", (), {"state": "unknown", "code": "send_error", "order_no": ""})()
        self.counters.sent += 1  # Reached (or may have reached) the SDK call.
        if outcome.state == "accepted":
            self.counters.accepted += 1
            return self.record(order, (
                f"{order.request_id}:accepted", row.owner, f"已送出 {request.symbol} {self.word(request)} "
                f"{request.shares} 股 @ {money(request.price)}（委託書號 {outcome.order_no}）。"),
                state="accepted", order_no=outcome.order_no)
        if outcome.state == "rejected":
            self.counters.rejected += 1
            stored = self.record(order, (
                f"{order.request_id}:rejected", row.owner,
                f"{request.symbol} {self.word(request)} 被元大拒絕（{outcome.code}），沒有成交。"),
                state="rejected", code=outcome.code)
            return stored and request.side != "buy"  # A refused buy stops the other legs too.
        self.counters.unknown += 1
        self.record(order, (
            f"{order.request_id}:unknown", row.owner,
            f"{request.symbol} {self.word(request)} 送出結果不明，系統會用委託回報對帳，不會重送。"),
            state="unknown", code=outcome.code)
        return False

    # -- the broker's answer must not get lost ------------------------------
    def record(self, order, notice, **values):
        """Store what the broker answered. Yuanta rewrites our id in its reports, so an order number
        that is not stored can neither be reconciled nor cancelled: a database blip is retried here,
        then kept in memory for the next passes, and the owner hears the number straight away."""
        self._answers[order.request_id] = (order, notice, values)
        for wait in RECORD_WAITS:
            if self.store_answer(order.request_id):
                return True
            self.retry_wait(wait)
        if self.store_answer(order.request_id):
            return True
        if notice and values["state"] in ("accepted", "unknown") and self.notify_send is not None:
            try:  # LINE does not need our database.
                self.notify_send(notice[1], notice[2] + "但系統資料庫暫時寫不進去，會再補寫；"
                                 "收到對帳通知前，請以元大 App 為準。", f"{order.request_id}:unstored")
            except Exception:
                pass
        return False

    def store_answer(self, request_id):
        """True when the kept answer is in the ledger (or no longer applies)."""
        order, notice, values = self._answers[request_id]
        try:
            fresh = next((o for o in self.orders_for(order.intent_id) if o.request_id == request_id), None)
            done = fresh is not None and all(getattr(fresh, k) == v for k, v in values.items())
            if fresh is not None and not done and fresh.state not in ("submitting", "unknown"):
                done = True  # Reconciled or settled meanwhile: the report is newer than the answer.
            elif not done:
                done = fresh is not None and ledger.move_order(fresh, notice=notice, **values)
        except Exception:  # Database down, or the ledger unreadable: keep the answer.
            return False
        if done:
            self._answers.pop(request_id, None)
        return done

    def tell_orphans(self, today):
        """Orders an earlier run was sending when it died: whether they reached the broker is not
        known, and the report could not name them. Said at once; never sent again, never guessed."""
        for o in self.orders_on(today.isoformat()):
            if o.state == "submitting" and o.request_id not in self._answers:
                row = self.intent(o.intent_id)
                self.notice(row, f"{o.request_id}:orphan",
                            f"{o.symbol} {'買進' if o.side == 'buy' else '賣出'}{'零股' if o.board == 'odd' else '整股'} "
                            f"{o.shares} 股 @ {money(o.price)} 送單途中程式中斷，不確定元大有沒有收到，可能會成交。"
                            "請到元大 App 確認，不要的話請自行刪單。系統不會重送，收盤後會再對帳。")

    def unreserve(self, intent_id, request_id):
        """Best effort: mark a reservation that never reached the provider as not sent, so it uses
        no limit and needs no report. If even that fails it stays 'submitting' and the close
        freezes the intent (fail-closed)."""
        try:
            mine = next((o for o in self.orders_for(intent_id) if o.request_id == request_id), None)
            if mine is not None and mine.state == "submitting":
                ledger.move_order(mine, state="rejected", code="pre_ledger_read")
                self.counters.rejected += 1
        except Halt:
            raise
        except Exception:
            pass

    @staticmethod
    def word(request):
        board = "零股" if request.board == "odd" else "整股"
        return ("買進" if request.side == "buy" else "賣出") + board

    # -- cancel ------------------------------------------------------------
    def cancel(self, row, local):
        """Cancel today's open orders; the intent ends at the close (or when none was sent).

        A cancel that did not go out, has no clear answer, or was cut off by a crash is tried again
        (CANCEL_TRIES per run) once a newer report still shows the order open. A refusal is final.
        Cancels go out until CANCEL_END (the provider's own limit), later than new orders. Anything
        not taken back by then, or a cancel refused or unclear, is told to the owner at once."""
        today = local.date()
        today_iso = today.isoformat()
        every = self.orders_for(row.id)
        if any(o.trade_date < today_iso and o.state not in ("closed", "rejected") for o in every):
            # An earlier day was never settled, so the fills are not certain. End it as frozen: final,
            # and unlike "cancelled" its open order does not hold back every later buy (entry gate).
            fresh = ledger.get_intent(row.id) or row
            ledger.move_intent(fresh, state="frozen", reason="cancel_unsettled", notice=(
                f"{row.id}:cancelled", f"下單 {row.id[:8]} 已取消，之後不會再掛單。之前有一天收盤沒有完成對帳，"
                "實際成交股數請以元大 App 為準。"))
            return
        orders = [o for o in every if o.trade_date == today_iso]
        if not [o for o in orders if o.state != "rejected"]:
            bought, _, sold = position(self.orders_for(row.id))
            ledger.move_intent(row, state="cancelled", reason="owner_cancel", notice=(
                f"{row.id}:cancelled", f"下單 {row.id[:8]} 已取消，目前這筆持有 {bought - sold} 股，之後不會再掛單。"))
            return  # Orders sent today are settled at the close, which then finishes the cancel.
        if not OPEN <= local.time() < CANCEL_END:
            # Still at risk: not ended at the broker and not fully filled, whatever we sent. A cancel
            # the broker accepted is not proof the order is gone until the report says so.
            still = [o for o in orders if o.state != "rejected"
                     and o.report_status not in TERMINAL_STATUS and o.filled < o.shares]
            if local.time() >= CANCEL_END and still:
                pending = sum(1 for o in still if o.cancel_state == "sent")
                detail = (f"其中 {pending} 筆已送出撤單但元大還沒回報撤銷，" if pending else "")
                self.notice(row, f"{row.id}:cancel_late:{today_iso}",
                            f"下單 {row.id[:8]} 到 {CANCEL_END:%H:%M} 撤單截止時，還有 {len(still)} 筆今天的委託"
                            f"沒有確認撤掉，{detail}可能還會成交，請到元大 App 確認並自行刪單。收盤後系統會結束這筆。")
            return
        kind = json.loads(row.payload).get("kind", "STOCK")
        for order in orders:
            if (order.cancel_state in ("sent", "rejected") or order.state != "accepted" or not order.order_no
                    or order.report_status in TERMINAL_STATUS or order.filled >= order.shares):
                continue  # Unknown orders wait for their order number.
            tries, read = self._cancel_tries.get(order.request_id, (0, None))
            if tries >= CANCEL_TRIES or (tries and read == self._last_report):
                continue  # Given up, or no newer report yet since the last try.
            if order.cancel_state and not self._seen.get(order.request_id):
                # Tried before (or cut off by a crash): only again when this run's report shows the
                # order, still open. Until such a report comes, the owner has to know.
                self.notice(row, f"{order.request_id}:cancel_retry",
                            f"{order.symbol} 委託 {order.order_no} 的撤單還沒有確認，現在仍可能成交。系統會再查，"
                            "急的話請直接到元大 App 刪單。")
                continue
            self._cancel_tries[order.request_id] = (tries + 1, self._last_report)
            if not ledger.move_order(order, cancel_state="requested"):
                continue
            request = so.OrderRequest(action="cancel", symbol=order.symbol, side=order.side, board=order.board,
                                      order_no=order.order_no, trade_date=today, request_id=so.new_request_id())
            original = so.OriginalOrder(order_no=order.order_no, trade_date=today,
                                        account=self.broker.settings.account, symbol=order.symbol, side=order.side,
                                        board=order.board, remaining_shares=order.shares - order.filled,
                                        price=Decimal(order.price))
            def same_order(order=order):
                """Right before the cancel goes out: the authenticated row still names this order."""
                try:
                    current = next((o for o in self.orders_for(row.id) if o.request_id == order.request_id), None)
                except Halt:
                    return False
                return current is not None and (current.order_no, current.state, current.cancel_state,
                                                current.symbol, current.side, current.board) == (
                    order.order_no, "accepted", "requested", order.symbol, order.side, order.board)
            try:
                outcome = self.broker.place_stock_order(request, limits=CANCEL_LIMITS, usage=so.DayUsage(),
                                                        instrument=so.Instrument(order.symbol, kind),
                                                        trading_day=True, original=original, confirmed=CONFIRMED,
                                                        guard=same_order)
                state = {"accepted": "sent", "rejected": "rejected"}.get(outcome.state, "unknown")
            except so.OrderNotSent:  # Failed before the SDK call: certainly not cancelled yet.
                state = "not_sent"
            except Exception:
                state = "unknown"
            given_up = state in ("not_sent", "unknown") and tries + 1 >= CANCEL_TRIES
            told = None
            if state == "rejected" or given_up:  # The owner has to look now.
                word = {"rejected": "被元大拒絕", "not_sent": "一直沒有送出"}.get(state, "結果不明")
                told = (f"{order.request_id}:cancel_{state}", row.owner,
                        f"{order.symbol} 委託 {order.order_no} 的撤單{word}，可能還會成交，請到元大 App 確認並自行刪單。")
            elif state != "sent" and tries == 0:  # Said at the first failure, not after the last.
                word = "沒有送出" if state == "not_sent" else "結果不明"
                told = (f"{order.request_id}:cancel_retry", row.owner,
                        f"{order.symbol} 委託 {order.order_no} 的撤單{word}，現在仍可能成交。系統會再試，"
                        "急的話請直接到元大 App 刪單。")
            # Not stored (database down): the row stays "requested" and is tried again.
            ledger.move_order(order, cancel_state="gave_up" if given_up else state, notice=told)

    # -- reconciliation: ReconciliationMixin (live_reconciliation.py) ----------
    @staticmethod
    def trade_mismatch(order, trade, account, market=""):
        """A trade row that does not belong to this order exactly (any field) stops settlement."""
        return live_matching.trade_mismatch(order, trade, account, market)

    @staticmethod
    def mismatch(order, item, account="", market=""):
        return live_matching.mismatch(order, item, account, market)

    # -- settlement: SettlementMixin (live_settlement.py) ------------------------
    # -- LINE ----------------------------------------------------------------
    def flush_notices(self, limit=5):
        if self.notify_send is None:
            return
        now = self._now if self._now is not None else datetime.now(TAIPEI).timestamp()
        if now < self._notices_after:
            return
        began = time.monotonic()
        due = [n for n in ledger.pending_notices(500) if self._notice_tries.get(n.event_id, (0, 0))[1] <= now]
        due.sort(key=lambda n: self._notice_tries.get(n.event_id, (0, 0))[0])  # One bad notice never holds up others.
        for notice in due[:limit]:
            try:
                self.notify_send(notice.owner, notice.text, notice.event_id)
            except Exception:
                # A short LINE outage must not use up every try within seconds.
                failures = self._notice_tries.get(notice.event_id, (0, 0))[0] + 1
                wait = NOTICE_RETRY[min(failures, len(NOTICE_RETRY) - 1)]
                now += time.monotonic() - began
                self._notice_tries[notice.event_id] = (failures, now + wait)
                # LINE is slow or down: at most one timeout per NOTICE_PAUSE, so cancels, orders
                # and reports are not kept waiting behind a queue of notices.
                self._notices_after = now + NOTICE_PAUSE
                ledger.mark_notice(notice.event_id, False)
                return
            ledger.mark_notice(notice.event_id, True)
            self._notice_tries.pop(notice.event_id, None)
            self.counters.notices_sent += 1


def needs_settle(today, read_rows=None):
    """True when an order that went out today still has to be settled (see jobs/trade_wake.py).

    Intents with no order today need no extra login: a later session carries on without it."""
    sent = {o.intent_id for o in ledger.orders_on(today.isoformat()) if reached_broker(o)}
    return any(row.id in sent for row in Executor.unsettled(today, read_rows))


def needs_run(today, read_rows=None):
    """True when some live intent needs the executor on this session day."""
    if read_rows is None and ledger.manifest_problem():
        return True  # Run, so the owner gets the alert (the executor sends nothing then).
    rows = ledger.live_intents() if read_rows is None else read_rows
    for row in rows:
        try:
            session = date.fromisoformat(json.loads(row.payload)["session"])
        except (KeyError, TypeError, ValueError):
            continue
        if row.state in ("holding", "cancel_requested") or (row.state in ("armed", "active") and session <= today):
            return True
    return False
