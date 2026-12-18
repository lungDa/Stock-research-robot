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
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time as clock_time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.providers import yuanta_spark_orders as so
from app.trading import live_ledger as ledger
from app.trading.order_intents import BUY_RULE_SESSION_DAY, BUY_RULE_UNTIL_FILLED, BUY_RULES, gain_target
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
# An order the broker still shows as 20 (委託成功, i.e. not cancelled/failed) after the close
# is final only when its fills stayed the same over this long after 13:40. The SDK has no
# "ended at the close" status for a normal ROD order (GetOrderTradeReport spec: 0/5/10/20/24/25/30),
# so waiting for a terminal status would freeze every day a sell does not fill.
SETTLE_STABLE = timedelta(minutes=10)
REPORT_EVERY = 20.0            # seconds between order/trade report reads
ORDER_NO = re.compile(r"[0-9A-Za-z]{5,6}")  # Same rule as the provider's reply parser.
LEASE_KEY = "trade:executor"
LEASE_SECONDS = 120
CONFIRMED = frozenset({"regular_qty_unit_lots"})  # Yuanta sample: APCode 0 OrderQty in lots.
ODD_APCODES = (4, 99)          # 盤中零股 is reported as 4 or 99
DAY_LIMIT_CODES = ("over_orders_per_day", "over_notional_per_day")  # Tomorrow is a new day.
TERMINAL_STATUS = (10, 24, 25, 30)  # failed, expired, price-stabilisation expired, cancelled
FINAL = frozenset(ledger.FINAL_STATES)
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
    basket_shapes: set = field(default_factory=set)  # How the report's BasketNo relates to ours (no values).


class Halt(Exception):
    """This executor must stop sending (lease lost)."""


def _dec(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() else None


def _int(value):
    """A whole number, or None (bools, fractions and text that is not a whole number are refused)."""
    if isinstance(value, bool) or value is None:
        return None
    number = _dec(value)
    if number is None or number != number.to_integral_value():
        return None
    return int(number)


def _yuanta_date(value):
    try:
        return date(int(value["ushtYear"]), int(value["bytMon"]), int(value["bytDay"]))
    except (KeyError, TypeError, ValueError):
        return None


def _trade_day(value):
    try:
        return datetime.fromisoformat(str(value)).astimezone(TAIPEI).date()
    except (TypeError, ValueError):
        return None


# enumMarketType (SDK manual): TWSE 1, TWOTC 2, TWSEODD 5, TWOTCODD 6; reports carry the name.
MARKETS = {"TW": {"TWSE", "TWSEODD", "1", "5"}, "TWO": {"TWOTC", "TWOTCODD", "2", "6"}}


def basket_matches(reported, request_id):
    """Only for orders without a number yet: exactly our id (letter case aside). Nothing looser."""
    return bool(reported) and reported.lower() == request_id.lower()


def basket_shape(reported, request_id):
    """A value-free label for how a reported BasketNo relates to ours (for the run summary)."""
    if not reported:
        return "empty"
    if reported == request_id:
        return "equal"
    if reported.lower() == request_id.lower():
        return "case"
    if request_id.lower().startswith(reported.lower()):
        return f"prefix{len(reported)}"
    return f"other{len(reported)}"


def market_ok(value, market):
    return str(value if value is not None else "").strip().upper() in MARKETS.get(market, set())


def money(value):
    return f"{Decimal(value):,.2f}".rstrip("0").rstrip(".")


def position(orders):
    """(bought, cost, sold) from settled order rows."""
    settled = [o for o in orders if o.state == "closed"]
    bought = sum(o.filled for o in settled if o.side == "buy")
    cost = sum((Decimal(o.filled_value) for o in settled if o.side == "buy"), Decimal("0"))
    sold = sum(o.filled for o in settled if o.side == "sell")
    return bought, cost, sold


NOT_SENT_CODES = ("halted", "orders_disabled")  # Stopped before the SDK call (see Executor.send).


def reached_broker(order):
    """True unless the order was stopped before the SDK call. A refusal from Yuanta still counts
    toward the day's limits: the order was sent (the owner's limit counts sends, 2026-12-18)."""
    if order.state != "rejected":
        return True
    code = order.code or ""
    return bool(code) and not code.startswith("pre_") and code not in NOT_SENT_CODES


def position_problem(intent, bought, sold):
    """'' when 0 <= sold <= bought <= the shares the order was confirmed for, else what is off."""
    total = sum(int(leg["shares"]) for leg in intent["legs"])
    if bought < 0 or sold < 0:
        return "negative"
    if bought > total:
        return "over_bought"
    if sold > bought:
        return "over_sold"
    return ""


def buy_stop(orders):
    """Why buying must not go on, from the order rows: refused or failed at Yuanta, or deleted in the App."""
    for o in orders:
        if o.side != "buy":
            continue
        if o.report_status == 10 or (o.state == "rejected" and o.code and not o.code.startswith("pre_")
                                     and o.code not in ("halted", "orders_disabled")):
            return "buy_rejected"
        if o.report_status == 30 and not o.cancel_state:
            return "buy_deleted_at_broker"
    return ""


def buy_rule(row, intent):
    """The buy rule the owner confirmed this order under, or None when it is not one we know.

    BUY_RULE_UNTIL_FILLED: unfilled shares are placed again every session. BUY_RULE_SESSION_DAY:
    the order's session only (09:00-13:20); unfilled at that close, the buying ends. A field that
    is present but not a known name (null included) is None: the caller freezes. Orders signed
    before cards stored the field cannot prove which card text the owner saw, so they keep the
    session-only rule (owner's choice, 2026-12-18): never more buying than certainly confirmed."""
    if "buy_rule" not in intent:
        return BUY_RULE_SESSION_DAY
    rule = intent["buy_rule"]
    return rule if isinstance(rule, str) and rule in BUY_RULES else None


def buy_left(intent, orders, rule, today=None):
    """Per board, the shares the intent still has to buy: its leg minus settled buy fills on that board.

    None at all once a buy order was refused or failed at Yuanta, or deleted in the App (see buy_stop),
    and none after the order's session for an order confirmed under the session-only rule."""
    left = {}
    session_only = rule == BUY_RULE_SESSION_DAY and (today is None or today.isoformat() != intent["session"])
    if buy_stop(orders) or session_only or rule not in BUY_RULES:
        return {leg["board"]: 0 for leg in intent["legs"]}  # Stop buying.
    for leg in intent["legs"]:
        filled = sum(o.filled for o in orders if o.state == "closed" and o.side == "buy" and o.board == leg["board"])
        left[leg["board"]] = max(0, int(leg["shares"]) - filled)
    return left


class Executor:
    def __init__(self, broker, *, env=None, is_session=None, notify_send=None, lease=None, clock=None):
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
        self.counters = Counters()
        self._last_report = None
        self._report = None
        self._seen = {}                         # request_id -> settled-consistent in the latest report
        self._settle_read = {}                  # request_id -> (filled, status) in the previous post-13:40 report
        self._settle_ok = {}                    # request_id -> final for settlement
        self._bands = {}
        self._owner_token = None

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

    def notice(self, row, event, text):
        ledger.notify(event, row.owner, text)

    def freeze(self, row, code, text):
        if row is None:
            return
        fresh = ledger.get_intent(row.id) or row
        if ledger.move_intent(fresh, state="frozen", reason=code):
            self.counters.frozen += 1
            self.notice(fresh, f"{fresh.id}:frozen",
                        f"下單 {fresh.id[:8]} 已暫停：{text}。請到元大 App 確認委託與庫存，系統不會再自動處理這筆。")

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
        orders = self.orders_for(row.id)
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
            return
        self.hold_lease()
        if problem:  # A row was deleted or put back: trust nothing, send nothing, tell the owner once a day.
            self.counters.halted += 1
            if self.owner:
                ledger.notify(f"manifest:{today.isoformat()}", self.owner,
                              "下單紀錄被改動或缺少，系統已停止所有自動下單。請到元大 App 確認委託與庫存，並通知維護。")
            self.flush_notices()
            return
        if self._last_report is None or monotonic - self._last_report >= REPORT_EVERY:
            self.refresh(today, monotonic, local)
        window = OPEN <= local.time() < LAST_SEND
        for row in self.live_rows():  # Re-read after reconciliation: freezes take effect now.
            try:
                self.act(row, local, today, window)
            except so.OrderRejected as exc:
                self.freeze(row, "rejected_" + exc.code, f"檢查未通過（{exc.code}）")
        if local.time() >= SETTLE_FROM:
            self.close_day(today, late=local.time() >= SETTLE_BY)
        self.flush_notices()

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
        if row.state == "armed" and session < today:
            if ledger.move_intent(row, state="expired", reason="session_passed"):
                self.notice(row, f"{row.id}:expired", f"下單 {row.id[:8]}（{intent['symbol']}）的買進日 {session} 已過，沒有送單。")
            return
        if session == today and row.state == "armed":
            if window:
                self.buy(row, intent, local, rule)
            return
        if row.state in ("active", "holding") and session <= today:
            if session < today:
                prev = self.previous_session(today)
                if prev is None or row.reconciled_through < prev.isoformat():
                    self.freeze(row, "missed_close", f"{prev or '前一交易日'} 收盤後沒有完成對帳")
                    return
                if rule == BUY_RULE_SESSION_DAY and row.state == "active":
                    # Confirmed under the session-only rule and nothing bought (it may have been
                    # settled as "active" by a newer executor): end it, send nothing.
                    if ledger.move_intent(row, state="done", reason="not_filled"):
                        self.notice(row, f"{row.id}:legacy_end",
                                    f"{intent['symbol']} 買單在買進日 {session} 沒有成交；這筆是系統更新前建立的委託，"
                                    "沒有記錄續掛規則，所以不續掛，已結束。需要的話請重新下單。")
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
            self.buy(row, intent, local, rule)

    def buy(self, row, intent, local, rule):
        today = local.date()
        orders = self.orders_for(row.id)
        existing = {o.board for o in orders if o.side == "buy" and o.trade_date == today.isoformat()}
        left = buy_left(intent, orders, rule, today)
        todo = [{"board": board, "shares": shares} for board, shares in left.items()
                if shares > 0 and board not in existing]
        if not todo or self.kill_switch_on():
            return
        if self.buy_limits is None:  # No limit, no buying (owner, 2026-12-18); nothing frozen.
            self.limits_notice("buy", self.buy_limit_error, today)
            if row.state == "armed":
                ledger.move_intent(row, state="active")  # Started: the buy rule decides what follows.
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
        if row.state == "armed" and not ledger.move_intent(row, state="active"):
            return  # Someone else moved it; the next pass rereads.
        for request in requests:
            if not self.send(row, request, instrument, self.buy_limits, today, allowed=("active", "holding")):
                break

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
        target = Decimal(intent["sell_price"])
        pct = intent.get("sell_gain_pct")
        if pct:
            if bought <= 0 or cost <= 0:
                return None
            vwap = cost / bought
            target = min(target, gain_target(vwap, Decimal(pct), intent["kind"], today))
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
            if request.side == "buy":
                return True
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
            ledger.move_order(order, state="rejected", code="halted")
            self.counters.halted += 1
            return False
        except so.OrderRejected as exc:
            ledger.move_order(order, state="rejected", code="pre_" + exc.code)
            self.counters.rejected += 1
            self.notice(row, f"{order.request_id}:pre", f"{request.symbol} {self.word(request)} 送出前檢查未通過（{exc.code}），沒有送出。")
            return False
        except PermissionError:
            ledger.move_order(order, state="rejected", code="orders_disabled")
            self.counters.rejected += 1
            self.notice(row, f"{order.request_id}:off", f"{request.symbol} {self.word(request)} 沒有送出：正式下單開關未開。")
            return False
        except Exception:  # The SDK may have sent it: unknown, reconcile from the report.
            outcome = type("O", (), {"state": "unknown", "code": "send_error", "order_no": ""})()
        self.counters.sent += 1  # Reached (or may have reached) the SDK call.
        if outcome.state == "accepted":
            ledger.move_order(order, state="accepted", order_no=outcome.order_no)
            self.counters.accepted += 1
            self.notice(row, f"{order.request_id}:accepted",
                        f"已送出 {request.symbol} {self.word(request)} {request.shares} 股 @ {money(request.price)}（委託書號 {outcome.order_no}）。")
            return True
        if outcome.state == "rejected":
            ledger.move_order(order, state="rejected", code=outcome.code)
            self.counters.rejected += 1
            self.notice(row, f"{order.request_id}:rejected",
                        f"{request.symbol} {self.word(request)} 被元大拒絕（{outcome.code}），沒有成交。")
            return request.side != "buy"  # A refused buy stops the other legs too.
        ledger.move_order(order, state="unknown", code=outcome.code)
        self.counters.unknown += 1
        self.notice(row, f"{order.request_id}:unknown",
                    f"{request.symbol} {self.word(request)} 送出結果不明，系統會用委託回報對帳，不會重送。")
        return False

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
        """Cancel today's open orders once each; the intent ends at the close (or when none was sent).

        Cancels go out until CANCEL_END (the provider's own limit), later than new orders. Anything
        not taken back by then, or a cancel refused or unclear, is told to the owner at once."""
        today = local.date()
        today_iso = today.isoformat()
        orders = [o for o in self.orders_for(row.id) if o.trade_date == today_iso]
        if not [o for o in orders if o.state != "rejected"]:
            bought, _, sold = position(self.orders_for(row.id))
            if ledger.move_intent(row, state="cancelled", reason="owner_cancel"):
                self.notice(row, f"{row.id}:cancelled", f"下單 {row.id[:8]} 已取消，目前這筆持有 {bought - sold} 股，之後不會再掛單。")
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
            if (order.cancel_state or order.state != "accepted" or not order.order_no
                    or order.report_status in TERMINAL_STATUS or order.filled >= order.shares):
                continue  # One attempt per order; unknown orders wait for their order number.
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
            except Exception:
                state = "unknown"
            ledger.move_order(order, cancel_state=state)
            if state != "sent":  # One attempt only: the owner has to look now.
                word = "被元大拒絕" if state == "rejected" else "結果不明"
                self.notice(row, f"{order.request_id}:cancel_{state}",
                            f"{order.symbol} 委託 {order.order_no} 的撤單{word}，可能還會成交，請到元大 App 確認並自行刪單。")

    # -- reconciliation ------------------------------------------------------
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
            if order.state in ("submitting", "unknown"):
                values["state"] = "accepted"
            traded = sum(_int(t.get("OkQty")) for t in mine)
            consistent = traded == filled
            if consistent:  # Only take fills when the trade list adds up to the order's total.
                cost = sum((_dec(t.get("SPrice")) * _int(t.get("OkQty")) for t in mine), Decimal("0"))
                values.update(filled=filled, filled_value=f"{cost:.4f}")
                if filled > order.filled:
                    self.notice(row, f"{order.request_id}:fill:{filled}",
                                f"{order.symbol} {'買進' if order.side == 'buy' else '賣出'}成交 {filled}/{order.shares} 股。")
            if ledger.move_order(order, **values):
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

    @staticmethod
    def trade_mismatch(order, trade, account, market=""):
        """A trade row that does not belong to this order exactly (any field) stops settlement."""
        price = _dec(trade.get("OPrice"))
        return (str(trade.get("CompanyNo") or "").strip() != order.symbol
                or not market_ok(trade.get("MarketNo"), market)
                or str(trade.get("Account") or "").strip().upper() != account
                or str(trade.get("BS") or "").strip() != ("B" if order.side == "buy" else "S")
                or _int(trade.get("OrderType")) != 0
                or price is None or abs(price - Decimal(order.price)) > Decimal("0.0001"))

    @staticmethod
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
        if ledger.move_intent(row, **values):
            self.counters.closed_days += 1
            if not quiet:
                self.notice(row, f"{row.id}:close:{today_iso}", text)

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

    # -- LINE ----------------------------------------------------------------
    def flush_notices(self, limit=5):
        if self.notify_send is None:
            return
        for notice in ledger.pending_notices(limit):
            try:
                self.notify_send(notice.owner, notice.text, notice.event_id)
                ledger.mark_notice(notice.event_id, True)
                self.counters.notices_sent += 1
            except Exception:
                ledger.mark_notice(notice.event_id, False)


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
