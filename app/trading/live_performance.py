"""Read-only performance and execution report for system-managed live orders.

Scope: orders this system placed (live_intents / live_orders), settled fills only,
fees and tax ESTIMATED from fee_model at the standard rate (the broker's real
discount and any trades made in the broker App are not seen). Realized P&L uses a
moving-average cost per intent, buy fees included in cost. Sells only cover shares
held from earlier sessions (the executor sells from the session after a fill), so
on one date sells are matched before that date's buys.

Never writes the ledger, never calls the broker. read_live_performance() uses one
MAC-verified snapshot and returns no numbers when the ledger fails verification.
"""
import json
import re
from collections import defaultdict
from datetime import date, datetime, time
from decimal import Decimal

from app.services.freshness import TAIPEI
from app.trading.fee_model import fees_for_gross
from app.trading.live_calculations import _dec
from app.trading.performance_stats import RealizedEvent, summarize_realized_pnl

OPEN_STATES = ("submitting", "accepted", "unknown")
ORDER_STATES = OPEN_STATES + ("rejected", "closed")
KINDS = ("STOCK", "ETF")
ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
SCOPE = "system_orders_settled_fills_estimated_fees"


def estimated_fees(gross, side, kind):
    """(broker fee, tax) on one order's filled value: standard rate, 20 TWD minimum, whole TWD."""
    return fees_for_gross(gross, side.upper(), kind)


def _session_close(day):
    return datetime.combine(date.fromisoformat(day), time(13, 30), TAIPEI)


def _intent_problem(intent):
    if not isinstance(intent, dict):
        return "payload_not_object"
    if not isinstance(intent.get("symbol"), str) or not intent["symbol"]:
        return "payload_symbol"
    if intent.get("kind") not in KINDS:
        return "payload_kind"
    if type(intent.get("shares")) is not int or intent["shares"] <= 0:
        return "payload_shares"
    return ""


def _order_problem(o, symbol):
    if o.side not in ("buy", "sell") or o.state not in ORDER_STATES:
        return "order_side_or_state"
    if o.symbol != symbol:
        return "order_symbol_mismatch"
    # Books are walked in string order, so only the canonical YYYY-MM-DD form is accepted.
    if not isinstance(o.trade_date, str) or not ISO_DAY.fullmatch(o.trade_date):
        return "order_date"
    try:
        date.fromisoformat(o.trade_date)
    except ValueError:
        return "order_date"
    price = _dec(o.price)
    if price is None or price <= 0 or type(o.shares) is not int or o.shares <= 0:
        return "order_price_or_shares"
    value = _dec(o.filled_value)
    if type(o.filled) is not int or o.filled < 0 or o.filled > o.shares or value is None or value < 0:
        return "fill_out_of_range"
    if (o.filled == 0) != (value == 0):
        return "fill_value_mismatch"
    if o.state == "rejected" and o.filled:
        return "rejected_with_fill"
    if o.filled:
        avg = value / o.filled
        # A limit order fills at or better than its limit (small tolerance for rounding).
        if (o.side == "buy" and avg > price * Decimal("1.0001")) or (
                o.side == "sell" and avg < price * Decimal("0.9999")):
            return "fill_beyond_limit"
    return ""


def _improvement_bps(side, limit, avg):
    diff = (limit - avg) if side == "buy" else (avg - limit)
    return diff / limit * 10000


def _intent_ledger(intent, orders):
    """Walk one intent's settled fills by date. Returns (book, problem)."""
    kind = intent["kind"]
    shares_held = bought = 0
    cost_held = Decimal(0)
    events = []
    for day in sorted({o.trade_date for o in orders}):
        todays = [o for o in orders if o.trade_date == day and o.state == "closed" and o.filled]
        sells = [o for o in todays if o.side == "sell"]
        buys = [o for o in todays if o.side == "buy"]
        sold = sum(o.filled for o in sells)
        if sold:
            if sold > shares_held:
                return None, "sold_more_than_held"
            proceeds = Decimal(0)
            for o in sells:
                gross = Decimal(o.filled_value)
                broker, tax = estimated_fees(gross, "sell", kind)
                proceeds += gross - broker - tax
            released = cost_held * sold / shares_held
            events.append((day, proceeds - released))
            cost_held -= released
            shares_held -= sold
        for o in buys:
            gross = Decimal(o.filled_value)
            broker, _ = estimated_fees(gross, "buy", kind)
            cost_held += gross + broker
            shares_held += o.filled
            bought += o.filled
    if bought > intent["shares"]:
        return None, "bought_more_than_intended"
    return {"events": events, "shares": shares_held, "cost": cost_held, "bought": bought}, ""


def _market(intent):
    return "TWO" if intent.get("market") == "TWO" else "TW"


def _close_slippage_bps(side, close, avg):
    """Average fill against the same session's official close; positive = worse for us
    (paid more on a buy, got less on a sell). The backtests assume a close fill plus
    0/5/10 bps per side, so this is the figure to compare those assumptions with."""
    diff = (avg - close) if side == "buy" else (close - avg)
    return diff / close * 10000


SIM_OUTCOMES = ("both_filled", "partial", "not_touched", "touched_unfilled", "through_unfilled",
                "filled_not_touched", "not_live", "no_bars", "unsupported")
NOT_LIVE_STATUS = (10, 30)  # Broker refused / deleted (App or LINE cancel): never a full session on the book.


def _simulate(o, side, summary, session):
    """06: one settled order against a touch-fill model on that session's 1-minute summary.

    Buy at limit L: the day's low reached L ("touched"), or went below it ("through", the
    stronger sign it should have filled). Sell mirrors it with the high. The baseline price
    is L itself: the ledger keeps no placement time, so the day's open or low may come from
    before the order was live. Odd-lot orders have no matching bars (regular board only).
    Returns (outcome, vwap Decimal or None)."""
    from app.day_trader import intraday as minute
    if o.board != "regular":
        return "unsupported", None
    if not o.filled and o.report_status in NOT_LIVE_STATUS:
        return "not_live", None
    if not minute.complete(summary, session):
        return "no_bars", None
    low, high, vwap = (_dec(str(summary.get(k))) for k in ("low", "high", "vwap"))
    limit = Decimal(o.price)
    if low is None or high is None or low <= 0 or high < low:
        return "no_bars", None
    touched = low <= limit if side == "buy" else high >= limit
    through = low < limit if side == "buy" else high > limit
    if o.filled:
        if not touched:
            return "filled_not_touched", vwap   # To look into: bars and report disagree.
        return ("both_filled" if o.filled >= o.shares else "partial"), vwap
    if not touched:
        return "not_touched", vwap
    return ("through_unfilled" if through else "touched_unfilled"), vwap


def _vwap_bps(side, vwap, avg):
    """Average fill against the session VWAP; positive = better for us (same sign as the limit check)."""
    diff = (vwap - avg) if side == "buy" else (avg - vwap)
    return diff / vwap * 10000


def build_live_performance(intents, orders, *, owner, sectors=None, closes=None, events_after=None, bars=None):
    """intents: rows with id, owner, payload (JSON), state; orders: rows of live_orders.

    Every intent is validated and its book rebuilt first; only a fully valid intent
    contributes to any figure, so one bad intent is listed in anomalies and the rest
    of the report still stands.

    bars: {(market, "YYYY-MM-DD", code): 1-minute session summary} (app.day_trader.intraday),
    used only to pair each settled order with a simulated touch fill (see _simulate).
    closes: {(market, "YYYY-MM-DD"): {code: Decimal close}} official session closes, used
    only to pair each settled fill with its session close (see _close_slippage_bps).

    events_after: "YYYY-MM-DD" or None. realized_events then counts only sessions after that
    day (the owner's entry-risk reset); every other figure is unchanged."""
    sectors = sectors or {}
    closes = closes or {}
    sim = {o: 0 for o in SIM_OUTCOMES}
    vs_vwap = {"buy": [], "sell": []}
    sim_recent = []
    mine = {}
    for row in intents:
        if row.owner != owner:
            continue
        try:
            mine[row.id] = (row, json.loads(row.payload))
        except (TypeError, ValueError):
            mine[row.id] = (row, None)
    by_intent = defaultdict(list)
    for o in orders:
        if o.intent_id in mine:
            by_intent[o.intent_id].append(o)

    anomalies, unsettled = [], []
    realized, trades = [], []
    positions = defaultdict(lambda: {"shares": 0, "cost": Decimal(0)})
    fills = {"buy": [], "sell": []}
    vs_close = {"buy": [], "sell": []}
    unpaired = {"buy": 0, "sell": 0}
    recent = []   # One row per settled fill, paired with its session close (06: order by order).
    submitted = defaultdict(int)
    filled_total = defaultdict(int)
    intended = bought_total = 0
    for intent_id, (row, intent) in sorted(mine.items()):
        rows = by_intent.get(intent_id, [])
        problem = "payload_unreadable" if intent is None else _intent_problem(intent)
        if not problem:
            problem = min({_order_problem(o, intent["symbol"]) for o in rows} - {""}, default="")
        book = None
        if not problem:
            book, problem = _intent_ledger(intent, rows)
        if problem:
            anomalies.append({"intent": intent_id[:8], "code": problem})
            continue
        # Valid: now it may contribute.
        settled_buys = [o for o in rows if o.side == "buy" and o.state == "closed"]
        if settled_buys:  # Counted once, however many sessions it was re-placed.
            intended += intent["shares"]
            bought_total += book["bought"]
        for o in rows:
            if o.state != "closed":
                continue
            if bars is not None and isinstance(o.trade_date, str):
                outcome, vwap = _simulate(o, o.side, bars.get((_market(intent), o.trade_date, o.symbol)),
                                          o.trade_date)
                sim[outcome] += 1
                pair = {"date": o.trade_date, "_at": float(getattr(o, "updated_at", 0) or 0), "symbol": o.symbol,
                        "side": o.side, "limit": str(Decimal(o.price)), "filled": o.filled, "shares": o.shares,
                        "outcome": outcome, "vwap": str(vwap) if vwap else None, "fill_vs_vwap_bps": None}
                if o.filled and vwap:
                    avg = Decimal(o.filled_value) / o.filled
                    pair["fill_vs_vwap_bps"] = float(_vwap_bps(o.side, vwap, avg))
                    vs_vwap[o.side].append((Decimal(o.filled_value), _vwap_bps(o.side, vwap, avg)))
                sim_recent.append(pair)
            submitted[o.side] += o.shares
            filled_total[o.side] += o.filled
            if o.filled:
                value = Decimal(o.filled_value)
                avg = value / o.filled
                fills[o.side].append((value, _improvement_bps(o.side, Decimal(o.price), avg)))
                close = _dec((closes.get((_market(intent), o.trade_date)) or {}).get(o.symbol))
                paired = close is not None and close > 0
                if paired:
                    vs_close[o.side].append((value, _close_slippage_bps(o.side, close, avg)))
                else:
                    unpaired[o.side] += 1
                recent.append({"date": o.trade_date, "_at": float(getattr(o, "updated_at", 0) or 0),
                               "symbol": o.symbol, "side": o.side, "shares": o.filled,
                               "limit": str(Decimal(o.price)), "average": str(avg.quantize(Decimal("0.0001"))),
                               "close": str(close) if paired else None,
                               "slippage_vs_close_bps": float(_close_slippage_bps(o.side, close, avg)) if paired else None})
        stamp_events = [RealizedEvent(_session_close(day), pnl, intent_id) for day, pnl in book["events"]]
        realized.extend(e for e, (day, _) in zip(stamp_events, book["events"])
                        if events_after is None or day > events_after)
        open_orders = [o for o in rows if o.state in OPEN_STATES]
        if open_orders or row.state == "frozen":
            unsettled.append(intent_id[:8])
        if book["shares"]:
            pos = positions[intent["symbol"]]
            pos["shares"] += book["shares"]
            pos["cost"] += book["cost"]
        elif book["bought"] and not open_orders and row.state in ("done", "cancelled") and stamp_events:
            # A completed round trip: everything bought was sold and nothing is pending.
            trades.append(RealizedEvent(stamp_events[-1].exit_at,
                                        sum((e.pnl_twd for e in stamp_events), Decimal(0)), intent_id))

    total_cost = sum((p["cost"] for p in positions.values()), Decimal(0))
    by_sector = defaultdict(Decimal)
    for symbol, p in positions.items():
        by_sector[sectors.get(symbol, "unknown")] += p["cost"]

    def weight(value):
        return float(value / total_cost) if total_cost else None

    def quality(side):
        rows = fills[side]
        value = sum((v for v, _ in rows), Decimal(0))
        paired = vs_close[side]
        paired_value = sum((v for v, _ in paired), Decimal(0))
        return {
            "filled_orders": len(rows),
            "value_weighted_improvement_bps": float(sum(v * b for v, b in rows) / value) if value else None,
            "aggregate_fill_ratio": (filled_total[side] / submitted[side]) if submitted[side] else None,
            "close_paired_orders": len(paired),
            "close_unpaired_orders": unpaired[side],
            "value_weighted_slippage_vs_close_bps": (float(sum(v * b for v, b in paired) / paired_value)
                                                     if paired_value else None),
        }

    q = Decimal("0.01")
    return {
        "status": "ok",
        "scope": SCOPE,
        "closed_trades": summarize_realized_pnl(trades),
        "realized_events": summarize_realized_pnl(realized),
        "open_positions": {
            symbol: {"shares": p["shares"], "cost_twd": str(p["cost"].quantize(q)),
                     "cost_weight": weight(p["cost"]), "sector": sectors.get(symbol, "unknown")}
            for symbol, p in sorted(positions.items())},
        "sector_cost_weights": {name: weight(value) for name, value in sorted(by_sector.items())},
        "concentration_basis": "share_of_open_position_cost_no_cash_no_quotes",
        "execution": {"buy": quality("buy"), "sell": quality("sell"),
                      "intent_buy_completion": (bought_total / intended) if intended else None,
                      "completion_basis": "intents_with_a_settled_buy_order_target_counted_once",
                      "improvement_basis": "limit_price_vs_average_fill_positive_is_better",
                      "slippage_basis": "average_fill_vs_official_session_close_positive_is_worse"},
        # Session, then when the row was settled (the ledger keeps no fill time); the sort key
        # is dropped from the output.
        "simulation": {
            "model": "touch_fill_at_limit_on_session_1m_bars",
            "basis": "no_placement_time_day_low_high_may_precede_the_order",
            "outcomes": sim,
            "paired_orders": sum(sim[k] for k in SIM_OUTCOMES if k not in ("not_live", "no_bars", "unsupported")),
            "settled_orders": sum(sim.values()),
            "value_weighted_fill_vs_vwap_bps": {
                side: (float(sum(v * b for v, b in vs_vwap[side]) / sum(v for v, _ in vs_vwap[side]))
                       if vs_vwap[side] else None) for side in ("buy", "sell")},
            "recent": [{k: v for k, v in r.items() if k != "_at"} for r in
                       sorted(sim_recent, key=lambda r: (r["date"], r["_at"], r["symbol"], r["side"]))[-RECENT_FILLS:]],
        },
        "recent_fills": [{k: v for k, v in r.items() if k != "_at"} for r in
                         sorted(recent, key=lambda r: (r["date"], r["_at"], r["symbol"], r["side"]))[-RECENT_FILLS:]],
        "unsettled_intents": unsettled,
        "anomalies": anomalies,
    }


RECENT_FILLS = 10          # Settled fills listed one by one (newest last).
CLOSE_KEYS_PER_READ = 80      # app.db.get_many refuses more keys than this in one call.
CLOSE_READ_SECONDS = 4.0      # Per read; the LINE reply must not wait on prices.


def session_closes(intents, orders, owner, read_many=None):
    """(closes, status) for every (market, session) with a settled fill of this owner's orders,
    from the dated whole-market snapshots jobs.recommend keeps. Only the traded codes are
    kept. status: "ok", "partial" (some reads failed) or "unavailable" (none could be read);
    a session whose snapshot simply has no row is a missing price, not a failed read."""
    from app.services.market_coverage import date_rows
    if read_many is None:
        from app.db import get_many

        def read_many(keys):
            return get_many(keys, timeout_seconds=CLOSE_READ_SECONDS)
    markets = {}
    for row in intents:
        if row.owner == owner:
            try:
                markets[row.id] = _market(json.loads(row.payload))
            except (TypeError, ValueError, AttributeError):
                continue
    wanted = defaultdict(set)
    for o in orders:
        if (o.intent_id in markets and o.state == "closed" and o.filled
                and isinstance(o.trade_date, str) and ISO_DAY.fullmatch(o.trade_date)):
            wanted[(markets[o.intent_id], o.trade_date)].add(o.symbol)
    if not wanted:
        return {}, "ok"
    pairs = sorted(wanted)
    out, failed = {}, 0
    for start in range(0, len(pairs), CLOSE_KEYS_PER_READ):
        batch = pairs[start:start + CLOSE_KEYS_PER_READ]
        keys = {pair: f"recommendations:prices:{pair[0]}:{pair[1]}" for pair in batch}
        try:
            docs = read_many(list(keys.values()))
        except Exception:
            failed += 1
            continue
        for (market, day), key in keys.items():
            rows = date_rows(docs.get(key) or {}, day)
            out[(market, day)] = {code: rows[code].get("close") for code in wanted[(market, day)] if code in rows}
    batches = -(-len(pairs) // CLOSE_KEYS_PER_READ)
    return out, ("ok" if not failed else "unavailable" if failed == batches else "partial")


def session_bars(intents, orders, owner, read_many=None):
    """{(market, day, code): 1-minute summary} for this owner's settled regular-board orders,
    from what jobs.spark_intraday stores (it also fetches live-order symbols). Missing = no pair."""
    from app.day_trader import intraday as minute
    if read_many is None:
        from app.db import get_many

        def read_many(keys):
            return get_many(keys, timeout_seconds=CLOSE_READ_SECONDS)
    markets = {}
    for row in intents:
        if row.owner == owner:
            try:
                markets[row.id] = _market(json.loads(row.payload))
            except (TypeError, ValueError, AttributeError):
                continue
    wanted = sorted({(markets[o.intent_id], o.trade_date, o.symbol) for o in orders
                     if o.intent_id in markets and o.state == "closed" and o.board == "regular"
                     and isinstance(o.trade_date, str) and ISO_DAY.fullmatch(o.trade_date)})
    out = {}
    for start in range(0, len(wanted), CLOSE_KEYS_PER_READ):
        batch = wanted[start:start + CLOSE_KEYS_PER_READ]
        keys = {item: minute.summary_key(item[1], f"{item[2]}.{item[0]}") for item in batch}
        docs = read_many(list(keys.values()))
        out.update({item: docs.get(key) for item, key in keys.items() if docs.get(key)})
    return out


def read_live_performance(owner, sectors=None, *, with_closes=False):
    """One verified snapshot; no figures at all if the ledger fails its integrity check."""
    from app.trading import live_ledger as ledger

    problem, intents, orders = ledger.snapshot()
    if problem:
        return {"status": "integrity_error", "reason": problem, "scope": SCOPE}
    intents = list(intents.values())
    closes, status = None, None
    if with_closes:
        try:
            closes, status = session_closes(intents, orders, owner)
        except Exception:
            closes, status = None, "unavailable"  # Prices are optional: the ledger figures still stand.
    bars = None
    if with_closes:
        try:
            bars = session_bars(intents, orders, owner)
        except Exception:
            bars = {}  # Optional too: the simulation then reports every order as no_bars.
    report = build_live_performance(intents, orders, owner=owner, sectors=sectors, closes=closes, bars=bars)
    if status is not None:
        report["execution"]["close_prices"] = status
    return report
