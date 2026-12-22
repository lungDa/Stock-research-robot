"""Entry-risk gate for NEW live buys (owner's rules, 2026-12-19; enforced from 2026-12-22).

New buys pause when realized P&L has fallen 10,000 TWD or more from its high, or after 3
losing trading days in a row, and STAY paused until the owner sends 「恢復買進」 on LINE:
the rules are checked on the worst point since the last reset (max drawdown, longest losing
run), so a later winning sell does not lift the pause by itself. Sells, cancels,
reconciliation and settlement never pass through here.

Fail closed: a buy is allowed only when the ledger reads cleanly and no rule fires. Anything
unreadable, any ledger anomaly, or an order of an earlier day still open on a live intent
blocks new buys too (their P&L is not known). 「恢復買進」 never acknowledges those: they
clear when the ledger is repaired or settles. Orders of frozen intents are excluded (frozen
is final, the owner was told to check them in the broker App) and only counted.

The reset record (trade:entry_reset, signed with TRADE_SIGNING_KEY) holds reset_through:
realized sessions up to that day no longer count. A record failing its check blocks, and a
new 「恢復買進」 replaces it.

TRADE_ENTRY_RISK_ENFORCE: unset, empty or "true" enforces; "false" turns enforcement off
(the shadow verdict is still recorded); any other value enforces and is reported invalid.
"""
import hashlib
import hmac
import json
import re

from app.trading.live_entry_risk import EntryRiskPolicy

RESET_KEY = "trade:entry_reset"
OPEN_STATES = ("submitting", "accepted", "unknown")
ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
HEX64 = re.compile(r"[0-9a-f]{64}")
LAST_SEND = (13, 20)  # = live_executor.LAST_SEND (not imported: this module must not import order code).
RESETTABLE = frozenset({"drawdown", "losing_sessions", "reset_bad"})
RESET_WRITE_SECONDS = 10


def enforce_setting(env):
    """(enforced, valid) from TRADE_ENTRY_RISK_ENFORCE."""
    raw = env.get("TRADE_ENTRY_RISK_ENFORCE")
    if raw is None or raw.strip().lower() in ("", "true"):
        return True, True
    if raw.strip().lower() == "false":
        return False, True
    return True, False


def _mac(key, body):
    data = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hmac.new(key.encode(), ("entry_reset" + data).encode(), hashlib.sha256).hexdigest()


def sign_reset(key, reset_through, line_ts, at):
    body = {"reset_through": reset_through, "line_ts": line_ts, "at": at}
    return {**body, "mac": _mac(key, body)}


def read_reset(record, key):
    """reset_through ("YYYY-MM-DD"), "" for no record yet, or None when the record is bad."""
    if record is None:
        return ""
    if not isinstance(record, dict) or not isinstance(key, str) or len(key) < 32:
        return None
    body = {k: record.get(k) for k in ("reset_through", "line_ts", "at")}
    mac = record.get("mac")
    if not (isinstance(mac, str) and HEX64.fullmatch(mac)) or not hmac.compare_digest(mac, _mac(key, body)):
        return None
    through = body["reset_through"]
    if not (isinstance(through, str) and ISO_DAY.fullmatch(through)) or type(body["line_ts"]) is not int:
        return None
    return through


def decide(intents, orders, owner, today, reset, policy=EntryRiskPolicy()):
    """Verdict from one verified ledger snapshot: codes and counts only (safe for public logs).

    intents: rows; orders: rows; today: date; reset: read_reset() result."""
    from decimal import Decimal
    from app.trading.live_performance import build_live_performance
    reasons = []
    if reset is None:
        reasons.append("reset_bad")
        reset = ""
    report = build_live_performance(intents, orders, owner=owner, events_after=reset or None)
    if report.get("status") != "ok":
        return {"blocked": True, "reasons": ["unavailable"]}
    if report["anomalies"]:
        reasons.append("partial")
    state = {row.id: row.state for row in intents if row.owner == owner}
    day = today.isoformat()
    earlier_open = [o for o in orders if o.intent_id in state and o.state in OPEN_STATES
                    and isinstance(o.trade_date, str) and o.trade_date < day]
    if any(state[o.intent_id] != "frozen" for o in earlier_open):
        reasons.append("unsettled")
    events = report["realized_events"]
    # Worst point since the reset, not the current one: the pause holds until 「恢復買進」.
    if Decimal(events["max_drawdown_twd"] or "0") >= policy.max_drawdown_twd:
        reasons.append("drawdown")
    if (events["max_consecutive_losing_exits"] or 0) >= policy.max_losing_sessions:
        reasons.append("losing_sessions")
    return {"blocked": bool(reasons), "reasons": reasons,
            "frozen_open_orders": sum(1 for o in earlier_open if state[o.intent_id] == "frozen")}


def reset_through_for(sent_at_ms, intents, orders, owner):
    """The last session a 「恢復買進」 sent at this LINE time may acknowledge: the day it was
    sent if sent after the last send time (else the day before), moved back before any
    session that had an order still open, or settled (closed) only after the command was sent. A delayed copy of the command can therefore never
    acknowledge a loss that was settled after it was sent. Orders of frozen intents are left
    out, as in decide()."""
    from datetime import date, datetime, timedelta
    from app.services.freshness import TAIPEI
    sent = datetime.fromtimestamp(sent_at_ms / 1000, TAIPEI)
    # Before the last send time a session can still get new orders (and later losses) after
    # the command runs: it is covered only from LAST_SEND on.
    day = sent.date() if (sent.hour, sent.minute) >= LAST_SEND else sent.date() - timedelta(days=1)
    state = {row.id: row.state for row in intents if row.owner == owner}
    for o in orders:
        if o.intent_id not in state or state[o.intent_id] == "frozen" or not isinstance(o.trade_date, str) \
                or not ISO_DAY.fullmatch(o.trade_date) or o.state == "rejected":
            continue
        traded = date.fromisoformat(o.trade_date)
        late = o.state != "closed" or not isinstance(o.updated_at, (int, float)) or o.updated_at * 1000 > sent_at_ms
        if traded <= day and late:
            day = traded - timedelta(days=1)
    return day.isoformat()


def gate(snapshot_rows, owner, today, key):
    """Never raises: any failure blocks. snapshot_rows: (intents dict, orders list) already verified."""
    from app.db import get
    try:
        intents, orders = snapshot_rows
        return decide(list(intents.values()), orders, owner, today, read_reset(get(RESET_KEY, None), key))
    except Exception:
        return {"blocked": True, "reasons": ["unavailable"]}


TEXT = {"drawdown": "已實現損益從高點回落 1 萬元以上",
        "losing_sessions": "連續 3 個交易日虧損",
        "unsettled": "前幾個交易日還有沒結算完的委託",
        "partial": "有下單紀錄異常，損益算不完整",
        "unavailable": "讀不到下單紀錄，無法確認風控",
        "reset_bad": "恢復買進的紀錄驗證失敗"}


def blocked_text(reasons):
    why = "、".join(TEXT.get(r, r) for r in reasons)
    tail = ("確認後傳「恢復買進」可恢復。" if set(reasons) <= RESETTABLE
            else "這種情況不能用 LINE 恢復，帳務恢復正常後會自動解除；請到元大 App 確認並通知維護。")
    return f"進場風控：{why}，今天暫停新的買單。賣單、撤單照常。{tail}"
