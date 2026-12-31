"""Price alerts (LINE 股價提醒) evaluated inside the intraday SPARK watcher.

``jobs.spark_live`` already logs in to Yuanta and polls the watchlist snapshot every few
seconds. This class adds the owner's alert symbols to that poll, turns each snapshot into a
verified quote and pushes one LINE message per symbol, direction and day when a quote
crosses a threshold (``price_alerts.evaluate_crossing``). It never touches orders.

The first sample of a symbol only sets a baseline, as does a rule edited after it.
"""
from datetime import datetime, time, timedelta

from app.services.freshness import TAIPEI
from app.services.price_alerts import MAX_ALERTS, MAX_QUOTE_AGE, SYMBOL, Quote, _price, evaluate_crossing

# evaluate_crossing drops pairs more than MAX_QUOTE_AGE apart (built for a trade stream). Polled
# snapshots of a thinly traded stock can be minutes apart, so a pair up to GAP_MAX apart is
# evaluated as if adjacent; the rule must still predate the earlier trade.
GAP_MAX = timedelta(minutes=15)
RULES_SECONDS = 60.0
POLL_SECONDS = 9.0      # Alert symbols are fetched in their own query, every third card poll.
SENDS_PER_POLL = 2      # LINE pushes are synchronous: at most ~12 s per poll, the rest queue.
MAX_POLL_ERRORS = 20    # Consecutive failed alert queries before alerts stop for this run.    # Re-read the rules (and eligibility) at most once a minute.
SENT_PREFIX = 'price_alerts:sent:'
WORDS = {'upper': ('漲到', '上限'), 'lower': ('跌到', '下限')}


def message(symbol, name, direction, price, threshold):
    moved, bound = WORDS[direction]
    label = f'{name} {symbol}' if name else symbol
    return f'股價提醒：{label} {moved} {price}，已達{bound} {threshold}。\n（元大即時成交價；提醒不會自動下單）'


class AlertWatch:
    """State for one watcher run. ``rules(owner)`` returns {symbol: rule}; ``send(owner,
    text, event_id)`` pushes LINE; ``read``/``write`` are the document store."""

    def __init__(self, owner, *, rules, eligible, send, read, write, monotonic):
        self.owner, self._rules, self._eligible = owner, rules, eligible
        self._send, self._read, self._write, self._monotonic = send, read, write, monotonic
        self._active = {}
        self._previous = {}
        self._next_rules = None
        self._next_poll = None
        self._pending = []
        self._errors = 0
        self.stopped = False
        self.counts = {'alert_symbols': 0, 'alerts_sent': 0, 'alert_send_failures': 0,
                       'alert_rule_errors': 0, 'alert_poll_errors': 0}

    def poll(self, fetch, now_fn):
        """One guarded alert step for the watcher loop: query, evaluate, send. Never raises."""
        if self.stopped:
            return
        try:
            if self._next_poll is None or self._monotonic() >= self._next_poll:
                self._next_poll = self._monotonic() + POLL_SECONDS
                symbols = self.symbols(now_fn())
                if symbols:
                    quotes = fetch(symbols)
                    self._errors = 0
                    self.observe(quotes, now_fn())   # The clock after the query, not before.
            self.flush()
        except Exception:
            self.counts['alert_poll_errors'] += 1
            self._errors += 1
            if self._errors >= MAX_POLL_ERRORS:
                self.stopped = True

    def symbols(self, local):
        """Alert symbols to poll now (refreshing the rules at most once a minute)."""
        if self._next_rules is None or self._monotonic() >= self._next_rules:
            self._next_rules = self._monotonic() + RULES_SECONDS
            try:
                desired = {}
                if self._eligible(self.owner):
                    desired = {s: dict(r) for s, r in self._rules(self.owner).items()
                               if SYMBOL.fullmatch(s) and isinstance(r, dict) and ('upper' in r or 'lower' in r)}
                if len(desired) > MAX_ALERTS:
                    desired = dict(sorted(desired.items())[:MAX_ALERTS])
            except Exception:
                self.counts['alert_rule_errors'] += 1
                desired = {}    # Fail closed: no alerts on unreadable rules.
            # A changed rule starts again from a fresh baseline.
            self._previous = {s: q for s, q in self._previous.items() if self._active.get(s) == desired.get(s)}
            self._active = desired
            self.counts['alert_symbols'] = max(self.counts['alert_symbols'], len(desired))
        return sorted(self._active)

    def observe(self, snapshots, now):
        """Evaluate one poll's snapshots; returns the number of alerts sent."""
        if not self._active or not isinstance(now, datetime) or now.utcoffset() is None:
            return 0
        day = now.astimezone(TAIPEI).date().isoformat()
        proof = {day: True}   # The watcher only runs on a verified session day.
        found = 0
        for symbol, rule in self._active.items():
            snap = snapshots.get(symbol)
            quote = _quote(symbol, snap)
            if quote is None:
                continue
            previous = self._previous.get(symbol)
            if previous is not None and quote.exchange_at <= previous.exchange_at:
                continue
            self._previous[symbol] = quote
            direction = _crossing(rule, previous, quote, now, proof)
            if direction:
                self._pending.append((day, symbol, (snap or {}).get('name'), direction, quote.price, rule))
                found += 1
        return found

    def flush(self, limit=SENDS_PER_POLL):
        """Try at most ``limit`` queued alerts; returns the number sent."""
        sent = attempts = 0
        while self._pending and attempts < limit:   # Attempts, not successes: LINE may be down.
            attempts += 1
            if self._notify(*self._pending.pop(0)):
                sent += 1
        return sent

    def _notify(self, day, symbol, name, direction, price, rule):
        threshold = rule[direction]
        key = SENT_PREFIX + self.owner + ':' + day
        mark = f'{symbol}:{direction}:{threshold}'
        try:
            record = self._read(key, {}) or {}
            if mark in (record.get('sent') or []):
                return False     # Once per symbol, direction, threshold and day.
            # LINE drops a repeated retry key, so a send whose mark failed to save is not doubled.
            self._send(self.owner, message(symbol, name, direction, price, threshold), f'alert:{day}:{mark}')
        except Exception:
            self.counts['alert_send_failures'] += 1
            return False     # Never stops the watcher (orders share it).
        self.counts['alerts_sent'] += 1
        try:
            self._write({key: {'sent': sorted(set(record.get('sent') or []) | {mark})}})
        except Exception:
            self.counts['alert_mark_failures'] = self.counts.get('alert_mark_failures', 0) + 1
        return True


def _crossing(rule, previous, quote, now, proof):
    if previous is None or not timedelta(0) < quote.exchange_at - previous.exchange_at <= GAP_MAX:
        return None
    try:
        updated = datetime.fromisoformat(rule['updated_at'])
    except (KeyError, TypeError, ValueError):
        return None
    if (updated.utcoffset() is None or previous.exchange_at <= updated
            or previous.exchange_at.astimezone(TAIPEI).time() < time(9)):   # No pre-open baseline.
        return None
    near = max(previous.exchange_at, quote.exchange_at - MAX_QUOTE_AGE + timedelta(milliseconds=1))
    paired = Quote(previous.symbol, previous.price, near, previous.source, previous.realtime_verified)
    return evaluate_crossing(rule, paired, quote, now=now, read=lambda *_: proof)


def _quote(symbol, snap):
    if not isinstance(snap, dict):
        return None
    try:
        price = _price(f"{snap['last']:.2f}")
        at = datetime.fromisoformat(snap['quote_time'])
    except (KeyError, TypeError, ValueError):
        return None
    if at.utcoffset() is None:
        return None
    return Quote(symbol, price, at, 'yuanta_spark', True)
