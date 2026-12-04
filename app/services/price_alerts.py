"""Personal Taiwan price thresholds and a fail-closed real-time crossing evaluator."""
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import re

from app.db import get, leased, put
from app.services.freshness import TAIPEI
from app.services.trading_calendar import session
from app.services.watchlist import watches

MAX_QUOTE_AGE = timedelta(seconds=30)
MAX_ALERTS = 30
SYMBOL = re.compile(r"[0-9]{4,6}[A-Z]?\.(?:TW|TWO)")
PRICE = re.compile(r"[0-9]{1,7}(?:\.[0-9]{1,2})?")
UPDATE = re.compile(r"(上限|下限)\s*([0-9]{1,7}(?:\.[0-9]{1,2})?)(?=$|\s|上限|下限)")
COMMAND = re.compile(r"(查股價提醒|股價提醒)(?=$|\s|[0-9])")
LIVE_SOURCES = frozenset({"yuanta_spark"})


def is_command(text):
    return COMMAND.match(text.strip()) is not None


def parse_command(text):
    text = text.strip()
    match = COMMAND.match(text)
    if match is None:
        return None
    tail = text[match.end():].strip()
    if match[1] == "查股價提醒":
        return "list", tail, {}
    if not tail:
        return "help", "", {}
    fields = tail.split(maxsplit=1)
    symbol = fields[0]
    rest = fields[1].strip() if len(fields) > 1 else ""
    if rest in ("取消", "取消上限", "取消下限"):
        return "remove", symbol, {"side": {"取消上限": "upper", "取消下限": "lower"}.get(rest)}
    updates = {}
    while rest:
        entry = UPDATE.match(rest)
        if entry is None:
            raise ValueError("格式：股價提醒 2330 上限 1000 下限 900")
        side = "upper" if entry[1] == "上限" else "lower"
        if side in updates:
            raise ValueError("上限或下限不能重複。")
        updates[side] = _price(entry[2])
        rest = rest[entry.end():].lstrip()
    if not updates:
        raise ValueError("格式：股價提醒 2330 上限 1000 下限 900")
    return "set", symbol, updates


def _price(value):
    if not isinstance(value, str) or not PRICE.fullmatch(value) or Decimal(value) <= 0:
        raise ValueError("股價必須大於 0，最多兩位小數。")
    return format(Decimal(value).normalize(), "f")


def _key(user):
    return "price_alerts:settings:" + user


def _stored(user):
    row = get(_key(user), {})
    if not isinstance(row, dict):
        raise ValueError("提醒設定暫時無法讀取。")
    return row


def list_rules(user):
    tracked = set(watches(user))
    return {symbol: rule for symbol, rule in sorted(_stored(user).items()) if symbol in tracked}


def change_rule(user, symbol, *, updates=None, remove=None, remove_all=False, now=None):
    """Save only the owner's rules; use a lease to serialize edits from chat."""
    if not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol):
        raise ValueError("僅支援已追蹤的台股。")
    key = _key(user)
    with leased("edit:" + key, 30) as ready:
        if not ready:
            raise ValueError("提醒設定更新中，請稍後再試。")
        all_rules = _stored(user)
        prior = all_rules.get(symbol, {})
        bounds = {side: prior[side] for side in ("upper", "lower") if side in prior}
        if remove_all:
            bounds.clear()
        if remove is not None:
            if remove not in ("upper", "lower"):
                raise ValueError("不支援的提醒方向。")
            bounds.pop(remove, None)
        if updates:
            if symbol not in watches(user):
                raise ValueError("請先追蹤這檔股票。")
            if not set(updates) <= {"upper", "lower"}:
                raise ValueError("不支援的提醒方向。")
            bounds.update({side: _price(value) for side, value in updates.items()})
        if "upper" in bounds and "lower" in bounds and Decimal(bounds["lower"]) >= Decimal(bounds["upper"]):
            raise ValueError("下限必須低於上限。")
        if not bounds:
            all_rules.pop(symbol, None)
        else:
            if symbol not in all_rules and len(all_rules) >= MAX_ALERTS:
                raise ValueError("提醒最多 30 檔，請先清除不用的設定。")
            at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            all_rules[symbol] = {**bounds, "updated_at": at.isoformat()}
        put(key, all_rules)
    return all_rules.get(symbol)


@dataclass(frozen=True)
class Quote:
    symbol: str
    price: str
    exchange_at: datetime
    source: str
    realtime_verified: bool = False


def evaluate_crossing(rule, previous, quote, *, now, read=get):
    """Pure alert decision; consumes licensed, verified trade quotes only.

    Returns exactly one direction or None. No notification, scheduler or writes.
    The first sample after a restart, config change or long gap establishes a new baseline.
    """
    if not isinstance(quote, Quote) or not isinstance(previous, Quote):
        return None
    if not isinstance(now, datetime) or now.utcoffset() is None:
        return None
    for sample in (previous, quote):
        if (sample.symbol != quote.symbol or not SYMBOL.fullmatch(sample.symbol)
                or sample.source not in LIVE_SOURCES or sample.realtime_verified is not True
                or not isinstance(sample.exchange_at, datetime) or sample.exchange_at.utcoffset() is None):
            return None
    if previous.source != quote.source or not timedelta(0) < quote.exchange_at - previous.exchange_at <= MAX_QUOTE_AGE:
        return None
    if not timedelta(0) <= now - quote.exchange_at <= MAX_QUOTE_AGE:
        return None
    now_local = now.astimezone(TAIPEI)
    previous_local = previous.exchange_at.astimezone(TAIPEI)
    quote_local = quote.exchange_at.astimezone(TAIPEI)
    if (previous_local.date() != now_local.date() or quote_local.date() != now_local.date()
            or not time(9) <= previous_local.time() <= quote_local.time() <= now_local.time() <= time(13, 30)
            or session(now_local.date(), read) is not True):
        return None
    try:
        updated_at = datetime.fromisoformat(rule["updated_at"])
        if updated_at.utcoffset() is None or previous.exchange_at <= updated_at:
            return None
        a, b = Decimal(_price(previous.price)), Decimal(_price(quote.price))
        upper = Decimal(_price(rule["upper"])) if "upper" in rule else None
        lower = Decimal(_price(rule["lower"])) if "lower" in rule else None
    except (KeyError, TypeError, ValueError):
        return None
    if upper is not None and a < upper <= b:
        return "upper"
    if lower is not None and a > lower >= b:
        return "lower"
    return None
