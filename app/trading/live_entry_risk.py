"""Shadow evaluation of the owner's live entry-risk rules (records only; never blocks).

Rules the owner chose (2026-12-19):
- realized P&L down 10,000 TWD or more from its high -> new buys would pause;
- 3 losing trading days in a row (days with realized P&L, summed per day) -> new buys would pause.
No single-stock or sector cap (concentration is reported only).

This module decides nothing for the executor. jobs.spark_live records the
verdict as codes only in its public result line, so the owner can see how often
the rules would have fired before any enforcement is built. Sells are never in
scope.
"""
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class EntryRiskPolicy:
    max_drawdown_twd: Decimal = Decimal("10000")
    max_losing_sessions: int = 3


def evaluate(report, policy=EntryRiskPolicy()):
    """Verdict from a live_performance report: codes and booleans only (safe for public logs)."""
    if not isinstance(report, dict) or report.get("status") != "ok":
        reason = report.get("reason") if isinstance(report, dict) else None
        return {"status": "unavailable", "reason": reason if reason in (
            "row_changed", "manifest_missing", "manifest_bad", "manifest_intents", "manifest_orders") else "report"}
    events = report["realized_events"]
    drawdown = Decimal(events["current_drawdown_twd"] or "0")
    losing = events["current_consecutive_losing_exits"]
    reasons = []
    if drawdown >= policy.max_drawdown_twd:
        reasons.append("drawdown")
    if losing >= policy.max_losing_sessions:
        reasons.append("losing_sessions")
    # Intents with ledger anomalies are left out of the figures: say the verdict is partial.
    return {"status": "partial" if report["anomalies"] else "ok", "mode": "shadow",
            "would_block_buys": bool(reasons), "reasons": reasons, "anomalies": len(report["anomalies"])}


SHADOW_TIMEOUT_SECONDS = 20.0


def shadow(owner, timeout=SHADOW_TIMEOUT_SECONDS, guard=None):
    """Never raises and never waits longer than timeout: a slow or failing read must not
    touch the run's own result. The read runs in a daemon thread; the job ends the
    process with os._exit, so a stuck read cannot hold the run open."""
    if not owner:
        return {"status": "unavailable", "reason": "no_owner"}
    import threading
    box = {}

    def work():
        if guard is not None:  # e.g. renew the executor lease; inside the bounded wait too
            try:
                guard()
            except Exception:
                box["verdict"] = {"status": "unavailable", "reason": "no_lease"}
                return
        try:
            from app.trading.live_performance import read_live_performance
            box["verdict"] = evaluate(read_live_performance(owner))
        except Exception:
            box["verdict"] = {"status": "unavailable", "reason": "error"}

    thread = threading.Thread(target=work, name="entry-risk-shadow", daemon=True)
    thread.start()
    thread.join(timeout)
    return box.get("verdict") or {"status": "unavailable", "reason": "timeout"}
