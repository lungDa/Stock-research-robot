"""Health of external data sources, kept per data use (not per host) in the KV store.

One record per logical source, e.g. ``disclosures:material:TWO`` or
``fundamentals:mopsfin_t187ap06_O_ci``: a host can answer one feed and still
fail another. Each job records the final outcome of one logical attempt after
its own retries; cache hits, cool-downs and busy leases are not recorded.
Each source has a single writer at a time (its job's lease), so a read-modify-
write is enough. Recording never raises: monitoring must not break a download.
"""
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from app.db import get, put

TAIPEI = ZoneInfo("Asia/Taipei")
PREFIX = "source_health:"
INDEX = "source_health:index"
OUTCOMES = ("ok", "partial", "fail", "stale_fallback")

# (name prefix, consecutive failures that warn, hours without a full success that warn)
RULES = (
    ("disclosures:", 3, 2),
    ("fundamentals:", 2, 72),
    ("universe:", 2, 48),
    ("catalog:", 2, 72),
)


def _rule(name):
    for prefix, fails, hours in RULES:
        if name.startswith(prefix):
            return fails, hours
    return 3, 48


def record(name, outcome, error=None, *, now=None):
    """Record one logical attempt. ``error`` is an exception class name only (public logs)."""
    if outcome not in OUTCOMES:
        raise ValueError("unknown outcome")
    try:
        now = time.time() if now is None else now
        day = datetime.fromtimestamp(now, TAIPEI).date().isoformat()
        old = get(PREFIX + name, {}) or {}
        counts = old.get("counts", {}) if old.get("day") == day else {}
        state = {**old, "day": day, "counts": {**counts, outcome: counts.get(outcome, 0) + 1},
                 "last_attempt_at": now, "first_seen_at": old.get("first_seen_at", now)}
        if outcome == "ok":
            state.update(last_ok_at=now, consecutive_failures=0)
        elif outcome == "partial":
            state.update(last_partial_at=now, consecutive_failures=0)
        else:
            state.update(last_fail_at=now, last_error=str(error or outcome)[:60],
                         consecutive_failures=int(old.get("consecutive_failures", 0)) + 1,
                         **({"last_fallback_at": now} if outcome == "stale_fallback" else {}))
        put(PREFIX + name, state)
        names = get(INDEX, []) or []
        if name not in names:
            put(INDEX, sorted({*names, name}))
    except Exception:
        pass


def problems(now=None, read=get):
    """Sources that need attention: [(name, reason)] with fixed reason codes."""
    now = time.time() if now is None else now
    out = []
    for name in read(INDEX, []) or []:
        state = read(PREFIX + name, {}) or {}
        fails, hours = _rule(name)
        if int(state.get("consecutive_failures", 0)) >= fails:
            out.append((name, f"consecutive_failures={state['consecutive_failures']}"))
            continue
        last_ok = state.get("last_ok_at")
        first = state.get("first_seen_at")
        # A source first seen less than `hours` ago has not had the chance to succeed yet.
        since = last_ok if isinstance(last_ok, (int, float)) else first
        if isinstance(since, (int, float)) and now - since > hours * 3600:
            out.append((name, f"no_full_success_{hours}h"))
    return out
