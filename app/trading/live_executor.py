"""Executes armed LINE-card orders through one logged-in SPARK session.

Owner's rules (2026-12-16):
* Buy day (the intent's session): from 09:00 place a resting limit ROD buy at
  the buy price for every leg (regular lots and intraday odd lot). Preflight
  checks every leg first; if any leg fails, nothing is sent.
* No sell on the buy day (intraday odd lots cannot be day-traded). From the
  next session on, every session from 09:00, place a resting limit ROD sell for
  the shares still held, at min(sell price, gain% above the average fill),
  never below that target, until everything is sold or the owner cancels.
* A buy or sell for one leg and one day is reserved in the ledger BEFORE it is
  sent and is never sent twice. Anything unclear freezes the intent and tells
  the owner on LINE; nothing is guessed.

The broker object is a logged-in ``SparkSession`` (or a fake in tests).
Public logs get counts only; details go to the owner's LINE.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import date, datetime, time as clock_time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.providers import yuanta_spark_orders as so
from app.trading import live_ledger as ledger
from app.trading.order_intents import gain_target
from app.trading.sizing import on_tick_grid
from app.services.freshness import TAIPEI

LOG = logging.getLogger(__name__)
LOT = 1000
OPEN = clock_time(9, 0)
LAST_SEND = clock_time(13, 25)
CLOSE_OUT = clock_time(13, 31)
REPORT_EVERY = 20.0            # seconds between order/trade report reads
CONFIRMED = frozenset({"regular_qty_unit_lots"})  # Yuanta sample: APCode 0 OrderQty in lots.
ODD_APCODES = (4, 99)          # 盤中零股 is reported as 4 or 99
SELL_LIMITS = so.OrderLimits(max_shares_per_order=999_000, max_notional_per_order=Decimal("1000000000"),
                             max_orders_per_day=200, max_notional_per_day=Decimal("100000000000"))


@dataclass
class Counters:
    sent: int = 0
    accepted: int = 0
    rejected: int = 0
    unknown: int = 0
    frozen: int = 0
    closed_days: int = 0
    notices_sent: int = 0
    errors: list = field(default_factory=list)


def _dec(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() else None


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


def money(value):
    return f"{Decimal(value):,.2f}".rstrip("0").rstrip(".")


class Executor:
    def __init__(self, broker, *, env=None, is_session=None, notify_send=None, lease=None):
        env = os.environ if env is None else env
        self.broker = broker
        self.key = env.get("TRADE_SIGNING_KEY", "")
        self.owner = env.get("TRADE_OWNER_LINE_ID", "").strip()
        self.limits = so.OrderLimits.from_env(env)
        self.is_session = is_session            # day -> True/False/None
        self.notify_send = notify_send          # (owner, text, key) -> None, raises on failure
        self.counters = Counters()
        self._last_report = None
        self._report = None
        self._closed = set()
        self._bands = {}
        self._kill_reader = None

    # -- helpers ---------------------------------------------------------
    def kill_switch_on(self):
        """True when new orders must not be sent (switch set, or unreadable)."""
        from app.db import get
        try:
            return bool(get("trade:kill", False))
        except Exception:
            return True

    def notice(self, row_or_owner, event, text):
        owner = row_or_owner if isinstance(row_or_owner, str) else row_or_owner.owner
        ledger.notify(event, owner, text)

    def freeze(self, row, code, text):
        if ledger.move_intent(row, state="frozen", reason=code):
            self.counters.frozen += 1
            self.notice(row, f"{row.id}:frozen", f"下單 {row.id[:8]} 已暫停：{text}。請到元大 App 確認委託與庫存，系統不會再自動處理這筆。")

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
            if not up or not down or not down < up:
                return None
            self._bands[cache_key] = so.PriceBand(symbol=symbol, day=today, down=down, up=up)
        return self._bands[cache_key]

    def usage(self, today):
        orders = [o for o in ledger.orders_on(today.isoformat()) if o.side == "buy" and o.state != "rejected"]
        return so.DayUsage(orders=len(orders),
                           notional=sum((Decimal(o.price) * o.shares for o in orders), Decimal("0")))

    @staticmethod
    def market_of(intent):
        return "TWO" if intent.get("market") == "TWO" else "TW"

    # -- main entry --------------------------------------------------------
    def step(self, now, monotonic):
        """One pass. Call every few seconds while the session is logged in."""
        local = now.astimezone(TAIPEI)
        today = local.date()
        if self.is_session(today) is not True:
            return
        rows = [r for r in ledger.live_intents() if r.state in ledger.LIVE_STATES]
        if not rows:
            self.flush_notices()
            return
        if self._last_report is None or monotonic - self._last_report >= REPORT_EVERY:
            self._report = self.broker.order_trade_report()
            self._last_report = monotonic
            self.reconcile(today)
        window = OPEN <= local.time() < LAST_SEND
        for row in rows:
            try:
                self.act(row, local, today, window)
            except so.OrderRejected as exc:
                self.freeze(row, "rejected_" + exc.code, f"檢查未通過（{exc.code}）")
        if local.time() >= CLOSE_OUT and today not in self._closed:
            self._report = self.broker.order_trade_report()
            self._last_report = monotonic
            self.reconcile(today)
            self.close_day(today)
            self._closed.add(today)
        self.flush_notices()

    # -- per intent --------------------------------------------------------
    def act(self, row, local, today, window):
        if not self.key or not ledger.verify(self.key, row):
            self.freeze(row, "bad_signature", "授權簽章不符")
            return
        if row.owner != self.owner:
            self.freeze(row, "wrong_owner", "不是設定的帳號")
            return
        intent = json.loads(row.payload)
        session = date.fromisoformat(intent["session"])
        if row.state == "cancel_requested":
            self.cancel(row, today, window)
            return
        if row.state == "armed":
            if session < today:
                if ledger.move_intent(row, state="expired", reason="session_passed"):
                    self.notice(row, f"{row.id}:expired", f"下單 {row.id[:8]}（{intent['symbol']}）的買進日 {session} 已過，沒有送單。")
                return
            if session > today or not window:
                return
        if session == today and row.state in ("armed", "active"):
            if window and not self.kill_switch_on():
                self.buy(row, intent, local)
            return
        if row.state in ("active", "holding") and session < today:
            prev = self.previous_session(today)
            if prev is None or row.reconciled_through < prev.isoformat():
                self.freeze(row, "missed_close", f"{prev or '前一交易日'} 收盤後沒有完成對帳")
                return
            if row.state == "holding" and window and not self.kill_switch_on():
                self.sell(row, intent, local)

    def buy(self, row, intent, local):
        today = local.date()
        legs = intent["legs"]
        existing = {(o.board, o.trade_date) for o in ledger.orders_for(row.id) if o.side == "buy"}
        todo = [leg for leg in legs if (leg["board"], today.isoformat()) not in existing]
        if not todo:
            return
        band = self.band(intent["symbol"], self.market_of(intent), today)
        if band is None:
            self.freeze(row, "no_band", "讀不到今日漲跌停")
            return
        instrument = so.Instrument(intent["symbol"], intent["kind"])
        price = Decimal(intent["buy_price"])
        usage = self.usage(today)
        requests = []
        for leg in todo:  # Preflight every leg before sending any.
            request = so.OrderRequest(action="new", symbol=intent["symbol"], side="buy", board=leg["board"],
                                      shares=int(leg["shares"]), price=price, request_id=so.new_request_id())
            so.validate(request, limits=self.limits, band=band, usage=usage, now=local,
                        account="S" + "0" * 11, instrument=instrument, trading_day=True,
                        production=True, confirmed=CONFIRMED)
            usage = so.DayUsage(orders=usage.orders + 1, notional=usage.notional + price * request.shares)
            requests.append(request)
        if row.state == "armed" and not ledger.move_intent(row, state="active"):
            return  # Someone else moved it; next pass rereads.
        for request in requests:
            self.send(row, request, band, instrument, self.usage(today), self.limits, today)

    def sell(self, row, intent, local):
        today = local.date()
        today_iso = today.isoformat()
        orders = ledger.orders_for(row.id)
        if any(o.side == "sell" and o.trade_date == today_iso for o in orders):
            return  # At most one sell per leg per day; already placed today.
        remaining = row.bought - row.sold
        if remaining <= 0:
            ledger.move_intent(row, state="done", reason="sold_out")
            return
        store = self.holding(intent["symbol"])
        if store is None:
            self.freeze(row, "no_inventory", "庫存查不到這檔股票")
            return
        tradable, lot = store
        if lot != LOT:
            self.freeze(row, "lot_size", f"交易單位不是 1000 股（{lot}）")
            return
        if tradable < remaining:
            self.freeze(row, "inventory_short", f"可賣股數 {tradable} 少於待賣 {remaining}")
            return
        band = self.band(intent["symbol"], self.market_of(intent), today)
        if band is None:
            self.freeze(row, "no_band", "讀不到今日漲跌停")
            return
        target = self.sell_target(row, intent, today)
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
        requests = []
        usage = so.DayUsage()
        for board, shares in parts:
            request = so.OrderRequest(action="new", symbol=intent["symbol"], side="sell", board=board,
                                      shares=shares, price=price, request_id=so.new_request_id())
            so.validate(request, limits=SELL_LIMITS, band=band, usage=usage, now=local,
                        account="S" + "0" * 11, instrument=instrument, trading_day=True,
                        production=True, confirmed=CONFIRMED)
            requests.append(request)
        for request in requests:
            self.send(row, request, band, instrument, so.DayUsage(), SELL_LIMITS, today)

    def sell_target(self, row, intent, today):
        target = Decimal(intent["sell_price"])
        pct = intent.get("sell_gain_pct")
        if pct and row.bought > 0:
            vwap = Decimal(row.cost) / row.bought
            target = min(target, gain_target(vwap, Decimal(pct), intent["kind"], today))
        return target

    def holding(self, symbol):
        summary = self.broker.store_summary() or {}
        tradable, lot, seen = 0, None, False
        for item in summary.get("StkStoreList") or []:
            if str(item.get("StkCode", "")).strip() != symbol or int(item.get("TradeKind", -1)) != 0:
                continue
            seen = True
            tradable += int(item.get("TradingQty") or 0)
            lot = int(item.get("LotSize") or 0)
        return (tradable, lot) if seen else None

    def send(self, row, request, band, instrument, usage, limits, today):
        if not ledger.reserve_order(request.request_id, row.id, request.side, request.board, today.isoformat(),
                                    request.symbol, request.shares, request.price):
            return  # This leg already has an order today.
        order = next(o for o in ledger.orders_for(row.id) if o.request_id == request.request_id)
        self.counters.sent += 1
        try:
            outcome = self.broker.place_stock_order(request, limits=limits, band=band, usage=usage,
                                                    instrument=instrument, trading_day=True, confirmed=CONFIRMED)
        except so.OrderRejected as exc:
            ledger.move_order(order, state="rejected", code="pre_" + exc.code)
            self.counters.rejected += 1
            self.notice(row, f"{order.request_id}:pre", f"{request.symbol} {self.word(request)} 送出前檢查未通過（{exc.code}），沒有送出。")
            return
        except PermissionError:
            ledger.move_order(order, state="rejected", code="orders_disabled")
            self.counters.rejected += 1
            self.notice(row, f"{order.request_id}:off", f"{request.symbol} {self.word(request)} 沒有送出：正式下單開關未開。")
            return
        except Exception as exc:  # The SDK may have sent it: unknown, reconcile from the report.
            outcome = type("O", (), {"state": "unknown", "code": "send_" + type(exc).__name__[:30], "order_no": ""})()
        if outcome.state == "accepted":
            ledger.move_order(order, state="accepted", order_no=outcome.order_no)
            self.counters.accepted += 1
            self.notice(row, f"{order.request_id}:accepted",
                        f"已送出 {request.symbol} {self.word(request)} {request.shares} 股 @ {money(request.price)}（委託書號 {outcome.order_no}）。")
        elif outcome.state == "rejected":
            ledger.move_order(order, state="rejected", code=outcome.code)
            self.counters.rejected += 1
            self.notice(row, f"{order.request_id}:rejected",
                        f"{request.symbol} {self.word(request)} 被元大拒絕（{outcome.code}），沒有成交。")
        else:
            ledger.move_order(order, state="unknown", code=outcome.code)
            self.counters.unknown += 1
            self.notice(row, f"{order.request_id}:unknown",
                        f"{request.symbol} {self.word(request)} 送出結果不明，系統會用委託回報對帳，不會重送。")

    @staticmethod
    def word(request):
        board = "零股" if request.board == "odd" else "整股"
        return ("買進" if request.side == "buy" else "賣出") + board

    # -- cancel ------------------------------------------------------------
    def cancel(self, row, today, window):
        today_iso = today.isoformat()
        open_orders = [o for o in ledger.orders_for(row.id)
                       if o.trade_date == today_iso and o.state in ("accepted", "unknown", "submitting")
                       and o.cancel_state not in ("sent",) and not (o.report_status in (10, 24, 25, 30))
                       and o.filled < o.shares]
        if not open_orders:
            if ledger.move_intent(row, state="cancelled", reason="owner_cancel"):
                self.notice(row, f"{row.id}:cancelled", f"下單 {row.id[:8]} 已取消，之後不會再掛單。")
            return
        if not window:
            return  # ROD orders end at the close; close_day finishes the cancel.
        kind = json.loads(row.payload).get("kind", "STOCK")
        for order in open_orders:
            if not order.order_no or order.state != "accepted":
                continue  # Unknown orders are cancelled once the report shows their order number.
            request = so.OrderRequest(action="cancel", symbol=order.symbol, side=order.side, board=order.board,
                                      order_no=order.order_no, trade_date=today, request_id=so.new_request_id())
            original = so.OriginalOrder(order_no=order.order_no, trade_date=today, account=self.broker.settings.account,
                                        symbol=order.symbol, side=order.side, board=order.board,
                                        remaining_shares=order.shares - order.filled, price=Decimal(order.price))
            if not ledger.move_order(order, cancel_state="requested"):
                continue
            try:
                outcome = self.broker.place_stock_order(request, limits=SELL_LIMITS, band=None, usage=so.DayUsage(),
                                                        instrument=so.Instrument(order.symbol, kind),
                                                        trading_day=True, original=original, confirmed=CONFIRMED)
                state = {"accepted": "sent", "rejected": "rejected"}.get(outcome.state, "unknown")
            except Exception:
                state = "unknown"
            ledger.move_order(order, cancel_state=state)

    # -- reconciliation ------------------------------------------------------
    def reconcile(self, today):
        report = self._report or {}
        today_iso = today.isoformat()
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
        for order in ledger.orders_on(today_iso):
            if order.state in ("rejected", "closed"):
                continue
            found = by_basket.get(order.request_id) or (by_no.get(order.order_no) if order.order_no else None)
            if not found:
                continue
            row = ledger.get_intent(order.intent_id)
            if len(found) != 1:
                self.freeze(row, "duplicate_report", "委託回報有重複的單")
                continue
            item = found[0]
            problem = self.mismatch(order, item)
            if problem:
                self.freeze(row, "report_" + problem, f"委託回報與送出內容不符（{problem}）")
                continue
            number = str(item.get("OrderNo") or "").strip()
            filled = int(item.get("OkQty") or 0)
            mine = [t for t in trades if str(t.get("OrderNo") or "").strip() == number
                    and str(t.get("CompanyNo") or "").strip() == order.symbol]
            traded = sum(int(t.get("OkQty") or 0) for t in mine)
            values = {"order_no": number, "report_status": int(item.get("OrderStatus") if item.get("OrderStatus") is not None else -1)}
            if order.state in ("submitting", "unknown"):
                values["state"] = "accepted"
            if traded == filled:  # Only take fills when the trade list adds up to the order's total.
                cost = sum((_dec(t.get("SPrice")) or Decimal("0")) * int(t.get("OkQty") or 0) for t in mine)
                values.update(filled=filled, filled_value=f"{cost:.4f}")
                if filled > order.filled:
                    self.notice(row, f"{order.request_id}:fill:{filled}",
                                f"{order.symbol} {'買進' if order.side == 'buy' else '賣出'}成交 {filled}/{order.shares} 股。")
            ledger.move_order(order, **values)

    @staticmethod
    def mismatch(order, item):
        if str(item.get("CompanyNo") or "").strip() != order.symbol:
            return "symbol"
        if str(item.get("BS") or "").strip() != ("B" if order.side == "buy" else "S"):
            return "side"
        apcode = int(item.get("APCode") if item.get("APCode") is not None else -1)
        if (order.board == "regular" and apcode != 0) or (order.board == "odd" and apcode not in ODD_APCODES):
            return "board"
        price = _dec(item.get("Price"))
        if price is None or abs(price - Decimal(order.price)) > Decimal("0.0001"):
            return "price"
        # Reports count shares (Yuanta: 5 lots reported as 5000). Anything else stops here.
        if int(item.get("OR_QTY") or 0) != order.shares:
            return "quantity"
        if int(item.get("OkQty") or 0) > order.shares:
            return "overfill"
        return ""

    def close_day(self, today):
        today_iso = today.isoformat()
        self.counters.closed_days += 1
        for row in ledger.live_intents():
            if row.state not in ("active", "holding", "cancel_requested"):
                continue
            intent = json.loads(row.payload)
            orders = [o for o in ledger.orders_for(row.id) if o.trade_date == today_iso]
            unresolved = [o for o in orders if o.state in ("submitting", "unknown")]
            if unresolved:
                self.freeze(row, "order_unresolved", "有委託在回報裡找不到")
                continue
            for order in orders:
                if order.state == "accepted":
                    ledger.move_order(order, state="closed")
            buys = [o for o in orders if o.side == "buy"]
            sells = [o for o in orders if o.side == "sell"]
            values = {"reconciled_through": today_iso}
            if buys:
                bought = sum(o.filled for o in buys)
                cost = sum((Decimal(o.filled_value) for o in buys), Decimal("0"))
                values.update(bought=row.bought + bought, cost=f"{Decimal(row.cost) + cost:.4f}")
            if sells:
                values["sold"] = row.sold + sum(o.filled for o in sells)
            bought, sold = values.get("bought", row.bought), values.get("sold", row.sold)
            if row.state == "cancel_requested":
                values.update(state="cancelled", reason="owner_cancel")
                text = f"下單 {row.id[:8]} 已取消。目前這筆持有 {bought - sold} 股，之後不會再掛單。"
            elif bought == 0 and not buys:
                values.update(state="done", reason="not_sent")
                text = f"{intent['symbol']} 今天沒有送出買單（未在交易時間內執行），這筆已結束，請重新下單。"
            elif bought == 0:
                values.update(state="done", reason="not_filled")
                text = f"{intent['symbol']} 買單今天沒有成交，這筆已結束。"
            elif sold >= bought:
                values.update(state="done", reason="sold_out")
                text = f"{intent['symbol']} 已全部賣出 {sold} 股。"
            else:
                values["state"] = "holding"
                avg = (Decimal(values.get("cost", row.cost)) / bought).quantize(Decimal("0.01"), ROUND_HALF_UP)
                text = (f"{intent['symbol']} 今日收盤：買進 {bought} 股（均價 {money(avg)}），已賣 {sold} 股，"
                        f"剩 {bought - sold} 股，下個交易日 09:00 掛賣單。")
            quiet = row.state == "holding" and not orders  # Nothing happened today (e.g. target above limit-up).
            if ledger.move_intent(row, **values) and not quiet:
                self.notice(row, f"{row.id}:close:{today_iso}", text)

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
    rows = ledger.live_intents() if read_rows is None else read_rows
    for row in rows:
        try:
            session = date.fromisoformat(json.loads(row.payload)["session"])
        except (KeyError, TypeError, ValueError):
            continue
        if row.state in ("holding", "cancel_requested") or (row.state in ("armed", "active") and session <= today):
            return True
    return False
