"""Read-only Yuanta SPARK SDK adapter.

The official SDK is a .NET 8 assembly loaded through pythonnet. It is never
committed to this repository; ``YUANTA_SPARK_SDK_DIR`` points at the official
package for the host OS (linux-x64 on GitHub Actions).

Safety rules enforced here:
- Only the read-only ``Get*Sync`` functions registered in ``QUERIES`` can be
  called through ``_call`` (including earmark, prefunded-margin and strategy
  *queries*). The one exception is ``place_stock_order`` (new and cancel stock
  orders only), which needs ``allow_orders=True`` on the session AND
  ``YUANTA_SPARK_ALLOW_PROD_ORDERS=true`` at send time, and validates the order
  itself. Every other SDK method that sends, changes or deletes is refused.
- Credentials come from the environment and are never logged. The login reply
  (customer name and national ID) is discarded without being inspected.
- Calls are spaced by Yuanta's published per-function limits.
- A session is single use: one Open, one Login, no automatic re-login.
"""
from __future__ import annotations

import base64
import binascii
import json
import math
import os
import queue
import re
import shutil
import sys
import tempfile
import threading
import time as _time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from app.services.freshness import TAIPEI

SOURCE = "yuanta_spark"
DAILY_SOURCE = "yuanta_spark_daily"
SYMBOL = re.compile(r"^([0-9]{4,6}[A-Z]?)\.(TW|TWO)$")
CODE = re.compile(r"^[0-9]{4,6}[A-Z]?$")
# Branch codes may contain a letter (e.g. 981R, written "S981r1691656" in Yuanta's
# own sample), so the 4-character branch part is alphanumeric. Case is kept.
STOCK_ACCOUNT = re.compile(r"^[Ss][0-9A-Za-z]{4}[0-9]{7}$")
FUTURES_ACCOUNT = re.compile(r"^[Ff][0-9A-Za-z]{17}$")
CLOCK = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]$")
MARKETS = {"TW": "TWSE", "TWO": "TWOTC"}
SUFFIXES = {name: suffix for suffix, name in MARKETS.items()}
ENVIRONMENTS = ("PROD", "UAT")
CURRENCIES = frozenset({"TWD", "USA", "CNA", "JPA"})

# KLineType member names exposed by the SDK, with Yuanta's documented limits:
# (days per single query, maximum days back from today).
PERIODS = {
    "1m": ("一分線", 1, 20),
    "5m": ("五分線", 5, 100),
    "15m": ("十五分線", 5, 100),
    "30m": ("三十分線", 5, 100),
    "60m": ("六十分線", 5, 100),
    "1d": ("日線", 365, 3650),
    "1w": ("周線", 5 * 365, 3650),
    "1mo": ("月線", 3650, 3650),
}
INTRADAY = frozenset({"1m", "5m", "15m", "30m", "60m"})
MAX_WATCHLIST = 600
MAX_INFO = 200

LOGIN_OK = frozenset({"0001", "00001"})
CONNECTED = 1
OPEN_FAILURES = {2: "disconnected", 3: "network_error", 4: "sdk_update_required", 5: "not_connected"}
SDK_MESSAGE = 100000
RTN_CODE = re.compile(r"-?[0-9]{4,5}")
# Fixed phrases of the SDK's own Login messages (decoded from DLL v2.2026.1203.0).
LOGIN_MESSAGES = (
    ("此帳號己登入過", "already_logged_in"),
    ("取得憑證失敗", "cert_read_failed"),
    ("憑證檢核失敗", "cert_verify_failed"),
    ("檢核憑證失敗", "cert_check_error"),
    ("輸入的憑證資訊異常", "cert_input_invalid"),
    ("登入資料無法取得", "no_login_reply"),
    ("認證資料無法取得", "no_auth_data"),
    ("憑證認證失敗", "cert_auth_failed"),
    ("條件單權限取得失敗", "no_strategy_permission"),
    ("連線異常", "connection_error"),
)
# Fixed server messages from the SDK's own error table (ErrMsgDis, DLL v2.2026.1203.0;
# 118 duplicates 117 and is left out).
# A refused Login reply's MsgContent is reported only as the number of the phrase
# it contains, because free text from the server may hold personal data.
SERVER_MESSAGES = (
    (101, '查無資料'),
    (102, '密碼凍結或未啟用'),
    (103, '密碼變更失敗，由於安全考量，此組密碼已被設限，請另設一組新的密碼(密碼過於簡單)'),
    (104, '密碼錯誤，請重新輸入'),
    (105, '密碼已凍結，請洽分公司開戶櫃檯重新申請'),
    (106, '帳號使用時間超過期限'),
    (107, '參數不足'),
    (108, '測試帳號期限已過'),
    (109, '已過下單日'),
    (110, '密碼只能為數字'),
    (111, '新密碼的長度過長或不足'),
    (112, '無此權限使用此功能'),
    (113, 'CA憑證認證失敗'),
    (114, 'CA憑證重複申請'),
    (115, '個人資料檢核失敗'),
    (116, '此IP無法登入'),
    (117, '連線逾時，請重新登入'),
    (119, '子帳號不正確'),
    (120, '子帳號不存在'),
    (121, '非實動交易客戶，請洽詢您的專屬營業員服務'),
    (122, 'SignOn密碼錯誤'),
    (123, 'SignOn使用者帳號已存在'),
    (124, '密碼只能為英數字'),
    (125, 'CA電子憑證已過期，請臨櫃註銷後，重新申請憑證!'),
    (126, '行動憑證未上傳，請先由網站上傳憑證！'),
    (127, '行動憑證已過期，請重新上傳憑證！'),
    (128, 'CA電子憑證已註銷，請重新申請憑證！'),
    (129, '查無客戶憑證資料，請重新申請憑證！'),
    (130, '憑證不符合，請檢查憑證或者臨櫃註銷後，重新申請憑證!'),
    (131, 'Base64編碼錯誤'),
    (132, '身分證字號不符'),
    (133, '出生年月日不符'),
    (134, '連絡電話不符'),
    (135, '未設定連絡電話'),
    (136, '未設定電子帳單Email'),
    (137, '客戶姓名不符'),
    (138, '通行密碼凍結，請重新申請'),
    (139, '通行密碼已失效，請重新申請'),
    (140, '錯誤已達上限，請洽分公司開戶櫃檯重新申請'),
    (141, '帳號輸入錯誤'),
    (142, '上傳查詢資料不正確'),
    (143, '密碼輸入錯誤(不能含有單引號)'),
    (145, '委託狀態異常，請查詢委託回報是否已接收或洽詢業務員！'),
    (146, '連線逾時，請重新查詢或洽詢所屬業務員、客服人員！'),
    (900, '系統錯誤'),
    (901, '資料庫讀寫錯誤'),
    (902, '電子護照執行錯誤'),
    (903, '執行登入發生錯誤'),
    (904, '等候逾時'),
    (905, '登入帳號不得為空白'),
    (906, 'SignOn認證失敗'),
    (907, '傳送SignOnServer失敗'),
    (908, '無法傳送給SignOnServer'),
    (909, 'SignOn執行發生例外'),
    (910, 'SignOn類別失敗'),
    (911, '系統因維護作業而暫停服務'),
    (912, 'WebQuery回傳失敗'),
    (913, 'PMMServer解密解壓失敗'),
)


def server_message_key(text):
    """Number of the longest known phrase in text, else None. Never returns text."""
    if not isinstance(text, str):
        return None
    hits = [(len(phrase), -key) for key, phrase in SERVER_MESSAGES if phrase in text]
    return -max(hits)[1] if hits else None


LOGIN_FAILURES = {3: "not_logged_in", 4: "wrong_account", 5: "no_permission", 9: "certificate_error",
                  10: "logged_out", 11: "account_error", 13: "usage_limit", 14: "suspended"}


class SparkError(RuntimeError):
    """A SPARK failure whose message is safe to log (no credentials or data)."""

    def __init__(self, code, detail=""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass(frozen=True)
class SparkSettings:
    sdk_dir: str
    account: str = field(repr=False)
    password: str = field(repr=False)
    pfx_path: str = field(default="", repr=False)
    pfx_password: str = field(default="", repr=False)
    environment: str = "PROD"

    @classmethod
    def from_env(cls, env=None, *, pfx_path=None):
        env = os.environ if env is None else env
        values = {
            "sdk_dir": env.get("YUANTA_SPARK_SDK_DIR", "").strip(),
            "account": "".join(env.get("YUANTA_SPARK_ACCOUNT", "").split()),
            "password": env.get("YUANTA_SPARK_PASSWORD", ""),
            "pfx_path": (pfx_path or env.get("YUANTA_SPARK_PFX_PATH", "")).strip(),
            "pfx_password": env.get("YUANTA_SPARK_PFX_PASSWORD", ""),
            "environment": env.get("YUANTA_SPARK_ENV", "PROD").strip().upper() or "PROD",
        }
        missing = [name for name in ("sdk_dir", "account", "password") if not values[name]]
        if missing:
            raise SparkError("not_configured", ",".join(missing))
        if not os.path.isabs(values["sdk_dir"]):
            raise SparkError("not_configured", "SDK directory must be absolute")
        if not (STOCK_ACCOUNT.fullmatch(values["account"]) or FUTURES_ACCOUNT.fullmatch(values["account"])):
            raise SparkError("invalid_account_format")
        if values["environment"] not in ENVIRONMENTS:
            raise SparkError("invalid_environment")
        if values["pfx_path"]:
            path = values["pfx_path"]
            if not os.path.isabs(path) or not os.path.isfile(path) or os.path.getsize(path) == 0:
                raise SparkError("invalid_certificate", "pfx must be an absolute path to a non-empty file")
            if not values["pfx_password"]:
                raise SparkError("not_configured", "pfx password")
        elif sys.platform != "win32":
            raise SparkError("not_configured", "pfx certificate is required outside Windows")
        return cls(**values)

    @property
    def kind(self):
        return "stock" if self.account[:1].upper() == "S" else "futures"


@contextmanager
def pfx_from_env(env=None, failures=None):
    """Yield an absolute certificate path.

    ``YUANTA_SPARK_PFX_PATH`` wins when set. Otherwise ``YUANTA_SPARK_PFX_B64``
    (a CI secret) is written to a private 0600 temp file removed afterwards.
    If removal fails, ``"pfx"`` is appended to ``failures`` when given (so the
    original error is kept); otherwise ``cleanup_failed`` is raised.
    """
    env = os.environ if env is None else env
    if env.get("YUANTA_SPARK_PFX_PATH", "").strip():
        yield env["YUANTA_SPARK_PFX_PATH"].strip()
        return
    encoded = "".join(env.get("YUANTA_SPARK_PFX_B64", "").split())
    if not encoded:
        yield ""
        return
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise SparkError("invalid_certificate", "YUANTA_SPARK_PFX_B64 is not base64") from None
    if not raw:
        raise SparkError("invalid_certificate", "empty certificate")
    folder = tempfile.mkdtemp(prefix="spark-pfx-")
    path = os.path.join(folder, "client.pfx")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        yield path
    finally:
        try:
            shutil.rmtree(folder)
        except OSError:
            if failures is None:
                raise SparkError("cleanup_failed", "certificate temp file") from None
            failures.append("pfx")


def pfx_expiry(path, password):
    """The certificate's last valid day (Taipei) as YYYY-MM-DD, or "" when it cannot be read.
    Nothing else of the certificate is returned; the caller must not print it (public logs)."""
    try:
        from cryptography.hazmat.primitives.serialization import pkcs12
        with open(path, "rb") as handle:
            _, cert, _ = pkcs12.load_key_and_certificates(handle.read(), (password or "").encode() or None)
        return cert.not_valid_after_utc.astimezone(TAIPEI).date().isoformat()
    except Exception:
        return ""


CERT_KEY = "spark:cert:expiry"


def record_cert_expiry(path, env, write):
    """Store the expiry day for jobs.ledger_check, which warns the owner. Never raises: a reminder
    must not stop a run. Returns a fixed word for the public result line."""
    day = pfx_expiry(path, env.get("YUANTA_SPARK_PFX_PASSWORD", "")) if path else ""
    if not day:
        return "unreadable"
    try:
        write({CERT_KEY: {"not_after": day}})
        return "recorded"
    except Exception:
        return "not_stored"


def split_symbol(symbol):
    match = SYMBOL.fullmatch(symbol) if isinstance(symbol, str) else None
    if not match:
        raise ValueError("SPARK supports listed/OTC symbols like 2330.TW or 6488.TWO")
    return MARKETS[match.group(2)], match.group(1)


def _shift_years(day, years):
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 29 Feb
        return day.replace(year=day.year + years, day=28)


def kline_windows(period, start, end, *, today):
    """Split [start, end] into the per-query windows Yuanta allows."""
    if period not in PERIODS:
        raise ValueError("unknown K-line period")
    if not all(type(value) is date for value in (start, end, today)):
        raise ValueError("start, end and today must be dates")
    _, span, lookback = PERIODS[period]
    if start > end or end > today:
        raise ValueError("invalid K-line date range")
    floor = today - timedelta(days=lookback) if period in INTRADAY else _shift_years(today, -(lookback // 365))
    if start < floor:
        raise ValueError(f"{period} K-line history starts at {floor.isoformat()}")
    windows, cursor = [], start
    while cursor <= end:
        if period in INTRADAY:
            stop = cursor + timedelta(days=span - 1)
        else:
            stop = _shift_years(cursor, span // 365) - timedelta(days=1)
        stop = min(end, stop)
        windows.append((cursor, stop))
        cursor = stop + timedelta(days=1)
    return windows


def _number(value):
    if isinstance(value, bool):
        raise ValueError("boolean is not a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite number")
    return number


def _count(value):
    if isinstance(value, int) and not isinstance(value, bool):
        if value < 0:
            raise ValueError("invalid count")
        return value
    number = _number(value)
    if number < 0 or number != int(number):
        raise ValueError("invalid count")
    return int(number)


def _stamp(value):
    """Convert a System.DateTime (or datetime) to Taipei time.

    .NET ``Kind`` Utc is converted; Local/Unspecified are exchange (Taipei) time.
    """
    if isinstance(value, datetime):
        return value.replace(tzinfo=TAIPEI) if value.tzinfo is None else value.astimezone(TAIPEI)
    parts = [int(getattr(value, name)) for name in ("Year", "Month", "Day", "Hour", "Minute", "Second")]
    micro = int(getattr(value, "Millisecond", 0) or 0) * 1000
    if str(getattr(value, "Kind", "")) == "Utc":
        return datetime(*parts, micro, tzinfo=timezone.utc).astimezone(TAIPEI)
    return datetime(*parts, micro, tzinfo=TAIPEI)


def _period_floor(period, first):
    """Earliest stamp a bar overlapping ``first`` may carry (period start)."""
    if period == "1w":
        return first - timedelta(days=first.weekday())
    if period == "1mo":
        return first.replace(day=1)
    return first


def parse_kline(result, symbol, period, *, first=None, last=None):
    """Validate a KLineResult.

    Returns ``(bars, rejected)``. Raises when the reply is malformed or for
    another symbol, a daily/intraday bar falls outside the requested window, or
    two bars for the same time disagree.
    """
    market, code = split_symbol(symbol)
    if result is None or not hasattr(result, "KLineList"):
        raise SparkError("malformed_reply", "KLineResult")
    if str(getattr(result, "StockCode", "")).strip() != code or str(getattr(result, "MarketNo", "")) != market:
        raise SparkError("symbol_mismatch")
    bars, rejected = {}, 0
    for row in list(result.KLineList or []):
        try:
            at = _stamp(row.TimeStamp)
            o, h, l, c = (_number(getattr(row, name)) for name in ("OpenPrice", "HighPrice", "LowPrice", "ClosePrice"))
            volume = _count(row.DealVol)
        except (AttributeError, TypeError, ValueError, OverflowError):
            rejected += 1
            continue
        if min(o, h, l, c) <= 0 or h < max(o, c, l) or l > min(o, c):
            rejected += 1
            continue
        # Weekly/monthly bars may be stamped at the period start, so they only
        # need to overlap the requested window.
        if first is not None and not _period_floor(period, first) <= at.date() <= last:
            raise SparkError("bar_out_of_range")
        key = at.isoformat() if period in INTRADAY else at.date().isoformat()
        # Volume unit (shares or lots) is not verified yet: keep it raw.
        item = {"time": key, "open": o, "high": h, "low": l, "close": c, "volume_raw": volume}
        if key in bars and bars[key] != item:
            raise SparkError("conflicting_bars")
        bars[key] = item
    return [bars[key] for key in sorted(bars)], rejected


QUOTE_FIELDS = {
    "open": "OpenPrice", "high": "HighPrice", "low": "LowPrice", "last": "DealPrice",
    "bid": "BuyPrice", "ask": "SellPrice", "previous_close": "YstPrice",
    "limit_up": "UpStopPrice", "limit_down": "DownStopPrice",
}


def parse_watchlist(result, symbols, *, now):
    """Map QueryWatchListResult rows to ``({symbol: snapshot}, rejected)``."""
    if result is None or not hasattr(result, "QueryWatchList"):
        raise SparkError("malformed_reply", "QueryWatchListResult")
    wanted = set(symbols)
    local_now = now.astimezone(TAIPEI)
    snapshots, rejected = {}, 0
    for row in list(result.QueryWatchList or []):
        try:
            suffix = SUFFIXES.get(str(row.MarketNo))
            symbol = f"{str(row.StkCode).strip()}.{suffix}"
            if not suffix or symbol not in wanted:
                rejected += 1
                continue
            item = {"symbol": symbol, "name": str(row.StkName or "").strip(), "source": SOURCE,
                    "fetched_at": local_now.isoformat(), "total_volume_raw": _count(row.TotalVol)}
            for name, attr in QUOTE_FIELDS.items():
                value = _number(getattr(row, attr))
                item[name] = value if value > 0 else None
            stamp = _stamp(row.Time)
            item["quote_time"] = stamp.isoformat()
        except (AttributeError, TypeError, ValueError, OverflowError):
            rejected += 1
            continue
        traded = [item[k] for k in ("open", "last") if item[k] is not None]
        high, low = item["high"], item["low"]
        if (high is not None and max(traded + [low or 0]) > high) \
                or (low is not None and traded and min(traded) < low) \
                or stamp > local_now + timedelta(minutes=5):
            rejected += 1
            continue
        if symbol in snapshots:
            raise SparkError("duplicate_symbol")
        snapshots[symbol] = item
    return snapshots, rejected


MAX_ITEMS = 20000
MAX_DEPTH = 8


def to_plain(value, *, depth=0):
    """Convert SDK result objects (public fields/properties) to JSON-safe data.

    Strict: oversized, too deep or unreadable replies raise instead of being
    silently truncated, so account data is never reported as complete when it
    is not.
    """
    if depth > MAX_DEPTH:
        raise SparkError("reply_too_deep")
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SparkError("malformed_reply", "non-finite number")
        return value
    if isinstance(value, datetime):
        return _stamp(value).isoformat()
    if isinstance(value, (list, tuple)):
        return _plain_items(value, depth)
    get_type = getattr(value, "GetType", None)
    if callable(get_type):
        kind = get_type()
        name = str(getattr(kind, "FullName", ""))
        if name == "System.DateTime":
            return _stamp(value).isoformat()
        if getattr(kind, "IsEnum", False):
            return str(value)
        if getattr(kind, "IsPrimitive", False) or name in ("System.String", "System.Decimal"):
            text = str(value)
            try:
                number = float(text)
            except ValueError:
                return text
            if not math.isfinite(number):
                raise SparkError("malformed_reply", "non-finite number")
            return int(text) if re.fullmatch(r"-?[0-9]+", text) else number
        if hasattr(value, "Count") and hasattr(value, "GetEnumerator"):
            return _plain_items(value, depth)
        out = {}
        for member in list(kind.GetFields()) + list(kind.GetProperties()):
            if getattr(member, "IsStatic", False):
                continue
            if hasattr(member, "GetIndexParameters") and len(member.GetIndexParameters()):
                continue
            try:
                item = getattr(value, member.Name)
            except Exception:
                raise SparkError("malformed_reply", "unreadable field") from None
            out[member.Name] = to_plain(item, depth=depth + 1)
        return out
    if hasattr(value, "__dict__"):
        return {key: to_plain(item, depth=depth + 1)
                for key, item in vars(value).items() if not key.startswith("_")}
    raise SparkError("malformed_reply", "unsupported value")


def _plain_items(items, depth):
    out = []
    for item in items:
        if len(out) >= MAX_ITEMS:
            raise SparkError("reply_too_large")
        out.append(to_plain(item, depth=depth + 1))
    return out


def shape(plain):
    """Describe a converted reply without any values (safe for public logs)."""
    if isinstance(plain, dict):
        return {"fields": len(plain),
                "lists": {key: len(item) for key, item in sorted(plain.items()) if isinstance(item, list)}}
    if isinstance(plain, list):
        return {"rows": len(plain)}
    return {"type": type(plain).__name__}


class RateLimiter:
    def __init__(self, intervals, clock=_time.monotonic, sleep=_time.sleep):
        self._intervals, self._clock, self._sleep = dict(intervals), clock, sleep
        self._last = {}

    def wait(self, function):
        gap = self._intervals[function]
        last = self._last.get(function)
        if last is not None:
            remaining = gap - (self._clock() - last)
            if remaining > 0:
                self._sleep(remaining)
        self._last[function] = self._clock()


# Registered read-only queries: name -> (SDK method, account kind, seconds
# between calls). Yuanta limits: GetKLine 1/s, other queries 3/s,
# GetPrefundedMargin 1 per 10 s, GetStockEarmark 1 per 4 s.
QUERIES = {
    "kline": ("GetKLineSync", "any", 1.1),
    "watchlist": ("GetWatchListAllSync", "any", 0.4),
    "stock_information": ("GetStockInformationSync", "any", 0.4),
    "tick_detail": ("GetStkTickDetailSync", "any", 0.4),
    "classify_price": ("GetStkClassifyPriceSync", "any", 0.4),
    "quote_list": ("GetQuoteListSync", "any", 0.4),
    "user_permission": ("GetUserPermissionSync", "any", 0.4),
    "order_trade_report": ("GetOrderTradeReportSync", "any", 0.4),
    "real_report": ("GetRealReportSync", "any", 0.4),
    "real_report_merge": ("GetRealReportMergeSync", "any", 0.4),
    "store_summary": ("GetStoreSummarySync", "stock", 0.4),
    "unrealized_detail": ("GetUnrealizedGainLossDetailSync", "stock", 0.4),
    "realized_gain_loss": ("GetHisRealizedGainLossSync", "stock", 0.4),
    "transaction_outlay": ("GetStkTransactionOutlaySync", "stock", 0.4),
    "bank_balance": ("GetBankBalanceSync", "stock", 0.4),
    "prefunded_margin": ("GetPrefundedMarginSync", "stock", 10.5),
    "stock_earmark": ("GetStockEarmarkSync", "stock", 4.5),
    "condition_strategy": ("GetConditionStrategySync", "stock", 0.4),
    "condition_strategy_history": ("GetHisConditionStrategySync", "stock", 0.4),
    "fut_store_summary": ("GetFutStoreSummarySync", "futures", 0.4),
    "ov_fut_store_summary": ("GetOVFutStoreSummarySync", "futures", 0.4),
    "fut_interest_store": ("GetFutInterestStoreSync", "futures", 0.4),
    "fut_deposit_optimum": ("GetFutDepositOptimumSync", "futures", 0.4),
    "fut_spread_store": ("GetFutSprStoreSync", "futures", 0.4),
}
QUERY_METHODS = frozenset(method for method, _, _ in QUERIES.values())
# Queries that never return account data.
MARKET_QUERIES = frozenset({"kline", "watchlist", "stock_information", "tick_detail", "classify_price", "quote_list"})


def _slash(day):
    if type(day) is not date:
        raise ValueError("expected a date")
    return day.strftime("%Y/%m/%d")


def _code(code):
    if code and not CODE.fullmatch(code):
        raise ValueError("invalid stock code")
    return code


def runtime_config_path(folder):
    """pythonnet needs both shared frameworks; the SDK references ASP.NET Core."""
    path = os.path.join(folder, "runtimeconfig.json")
    config = {"runtimeOptions": {"tfm": "net8.0", "frameworks": [
        {"name": "Microsoft.NETCore.App", "version": "8.0.0"},
        {"name": "Microsoft.AspNetCore.App", "version": "8.0.0"},
    ]}}
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(config, handle)
    return path


_SDK = None

KNOWN_LOG_TAGS = frozenset({
    "Open", "Close", "Dispose", "Login", "LogOut", "TestConnect", "GetAPIInfo",
    "GetAPIInfoForJson", "SetLogHandle", "OnResponse", "SendStockOrder", "SendStockOrderSync",
    "開啟連線", "關閉連線", "登入", "登出", "連線", "斷線", "憑證", "簽章", "加簽",
}) | QUERY_METHODS | frozenset(method[:-4] for method in QUERY_METHODS)
KNOWN_EXCEPTION_TYPES = frozenset({
    "System.ArgumentException", "System.ArgumentNullException", "System.ArgumentOutOfRangeException",
    "System.FormatException", "System.InvalidCastException", "System.InvalidOperationException",
    "System.IndexOutOfRangeException", "System.NotSupportedException", "System.NotImplementedException",
    "System.NullReferenceException", "System.ObjectDisposedException", "System.TimeoutException",
    "System.UnauthorizedAccessException", "System.OperationCanceledException",
    "System.AggregateException", "System.Exception",
    "System.IO.IOException", "System.IO.FileNotFoundException", "System.IO.DirectoryNotFoundException",
    "System.Net.WebException", "System.Net.Http.HttpRequestException",
    "System.Net.Sockets.SocketException", "System.Security.SecurityException",
    "System.Security.Authentication.AuthenticationException",
    "System.Security.Cryptography.CryptographicException",
    "System.Threading.Tasks.TaskCanceledException", "System.Text.Json.JsonException",
    "System.DllNotFoundException", "System.TypeInitializationException",
    "Grpc.Core.RpcException",
})
LOG_ERROR = re.compile(
    r"^[0-9]{4}/[0-9]{2}/[0-9]{2} [0-9:.]{8,20} \[Error\s*\] \[([^\]]{1,40})\]"
    r"(?: \[[0-9]{1,3}\]ExceptionType : \[([^\]]{1,120})\]\s*$)?"
)
LOG_TYPE = re.compile(r"^\[[0-9]{1,3}\]ExceptionType : \[([^\]]{1,120})\]\s*$")


def inspect_pfx(path, password):  # pragma: no cover - needs .NET (checked with the real runtime)
    """Return an error code when the certificate cannot be used, else None.

    Uses .NET's own X509 loader, the same stack the SDK uses. Never returns
    any field of the certificate itself.
    """
    import clr

    clr.AddReference("System.Security.Cryptography")
    from System import DateTime
    from System.Security.Cryptography.X509Certificates import X509Certificate2, X509KeyStorageFlags

    try:
        cert = X509Certificate2(path, password, X509KeyStorageFlags.EphemeralKeySet)
    except Exception:
        return "pfx_wrong_password_or_format"
    try:
        if not cert.HasPrivateKey:
            return "pfx_no_private_key"
        now = DateTime.Now
        if now > cert.NotAfter:
            return "pfx_expired"
        if now < cert.NotBefore:
            return "pfx_not_yet_valid"
        return None
    finally:
        cert.Dispose()


def sdk_log_summary(log_dir, limit=10):
    """Known error tags and .NET exception type names from SDK logs, nothing else.

    SDK logs can contain names, IDs and account data, so a value is kept only
    when it is in a fixed allowlist (tags) or is a known framework exception
    type. Everything else on the line is ignored.
    """
    found = []
    try:
        names = sorted(os.listdir(log_dir))
    except OSError:
        return found

    def add(item):
        if item not in found:
            found.append(item)
        return len(found) >= limit

    for name in names:
        try:
            with open(os.path.join(log_dir, name), "rb") as handle:
                raw = handle.read(2 * 1024 * 1024)
        except OSError:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("big5", "ignore")
        for line in text.splitlines():
            items = []
            match = LOG_ERROR.match(line)
            if match:
                if match.group(1) in KNOWN_LOG_TAGS:
                    items.append("tag:" + match.group(1))
                kind = match.group(2)
            else:
                only_type = LOG_TYPE.match(line)
                kind = only_type.group(1) if only_type else None
            if kind in KNOWN_EXCEPTION_TYPES:
                items.append("type:" + kind)
            for item in items:
                if add(item):
                    return found
    return found


def trader_ready(trader):  # pragma: no cover - needs .NET (checked with the real runtime)
    """False while the SDK's internal IsGsDisconnected flag is set; None if unreadable."""
    try:
        import clr
        from System.Reflection import BindingFlags

        field = clr.GetClrType(type(trader)).GetField(
            "IsGsDisconnected", BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public)
        return None if field is None else not bool(field.GetValue(trader))
    except Exception:
        return None


def load_sdk(sdk_dir):  # pragma: no cover - needs the official SDK and .NET 8
    """Load the official SDK through pythonnet once per process."""
    global _SDK
    if _SDK is not None:
        return _SDK
    dll = os.path.join(sdk_dir, "YuantaSparkAPI.dll")
    if not os.path.isabs(sdk_dir) or not os.path.isfile(dll):
        raise SparkError("sdk_missing", "YuantaSparkAPI.dll not found in YUANTA_SPARK_SDK_DIR")
    if sys.platform.startswith("linux") and not os.path.isfile(os.path.join(sdk_dir, "libYuantaCGCrypt.so")):
        # Without it Login cannot read the certificate (see scripts/spark_unpack.py).
        raise SparkError("sdk_crypto_missing", "libYuantaCGCrypt.so not found in YUANTA_SPARK_SDK_DIR")
    import pythonnet

    folder = tempfile.mkdtemp(prefix="spark-rt-")
    try:
        pythonnet.load("coreclr", runtime_config=runtime_config_path(folder))
    finally:
        shutil.rmtree(folder, ignore_errors=True)  # Holds no secrets.
    import clr

    clr.AddReference(dll)
    clr.AddReference("System.Collections")
    import YuantaOneAPI
    from System.Collections.Generic import List

    _SDK = (YuantaOneAPI, List)
    return _SDK


class SparkSession:
    """One logged-in, read-only SPARK connection. Single-use context manager."""

    def __init__(self, settings, *, sdk=None, list_type=None, log_dir=None, timeout=20.0,
                 limiter=None, clock=None, pfx_check=None, ready_check=None, allow_orders=False):
        if not isinstance(settings, SparkSettings):
            raise TypeError("settings must be SparkSettings")
        self.settings = settings
        if sdk is None:
            self._sdk, self._list = load_sdk(settings.sdk_dir)
            pfx_check = pfx_check or inspect_pfx
            ready_check = ready_check or trader_ready
        else:
            self._sdk, self._list = sdk, list_type
        self._pfx_check = pfx_check
        self._ready_check = ready_check
        self.connected_once = False
        # Raw refusal texts from the SDK/server. Kept in memory only, never logged;
        # jobs.spark_probe may seal them for the owner with a public key.
        self.refusal_texts = []
        # SDK logs may contain account data; a folder created here is deleted on close.
        self._owns_log_dir = not log_dir
        self._log_dir = log_dir or tempfile.mkdtemp(prefix="spark-log-")
        self._timeout = timeout
        self._limiter = limiter or RateLimiter({**{method: gap for method, _, gap in QUERIES.values()},
                                                "SendStockOrderSync": 1.0})
        self._now = clock or (lambda: datetime.now(TAIPEI))
        self._events = queue.Queue()
        self._trader = None
        self._handler = None
        self._state = "new"
        self._lock = threading.RLock()
        self._keep_values = True
        self.cleanup_failures = []
        # Sending orders needs this flag AND YUANTA_SPARK_ALLOW_PROD_ORDERS=true at send time.
        self._allow_orders = allow_orders is True

    @property
    def state(self):
        return self._state

    # SDK callback; runs on a .NET thread. Keep it minimal.
    def _on_response(self, mark, index, name, handle, value):
        # After login only event codes are kept, so account data never lingers.
        self._events.put((int(mark), int(index), str(name or ""), value if self._keep_values else None))

    def _await(self, accept, failure, what):
        deadline = _time.monotonic() + self._timeout
        while True:
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                raise SparkError("timeout", what)
            try:
                event = self._events.get(timeout=remaining)
            except queue.Empty:
                raise SparkError("timeout", what) from None
            reason = failure(event)
            if reason:
                raise SparkError(reason, what)
            if accept(event):
                return event

    def __enter__(self):
        with self._lock:
            return self._enter()

    def _enter(self):
        if self._state != "new":
            raise SparkError("session_reused")
        self._state = "opening"
        sdk = self._sdk
        try:
            self._trader = sdk.YuantaSparkAPITrader(self._log_dir)
            self._handler = sdk.OnResponseEventHandler(self._on_response)
            self._trader.OnResponse += self._handler
            self._open()
            self._login()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    @staticmethod
    def _connection_failure(event):
        mark, index, _, _ = event
        return OPEN_FAILURES.get(index) if mark == 0 else None

    def _open(self):
        self._trader.Open(getattr(self._sdk.enumEnvironmentMode, self.settings.environment))

        def failure(event):
            reason = self._connection_failure(event)
            if reason:
                return reason
            mark, index, _, value = event
            if mark == 0 and index == 0 and "無法" in str(value):
                return "open_failed"
            return None

        self._await(lambda e: e[0] == 0 and e[1] == CONNECTED, failure, "open")
        self._state = "connected"
        self.connected_once = True
        self._check_events()  # A disconnect right behind Connect must stop the login.
        self._wait_ready()

    def _wait_ready(self):
        """Wait until the SDK itself is ready for Login.

        The SDK posts Connect before it clears its internal IsGsDisconnected flag,
        and Login() returns False without any callback while that flag is set
        (decompiled DLL v2.2026.1203.0). Calling Login on the Connect event alone
        can lose that race, so poll the flag for a short while first.
        """
        if self._ready_check is None:
            return
        deadline = _time.monotonic() + min(self._timeout, 5.0)
        while True:
            ready = self._ready_check(self._trader)
            if ready is None or ready:
                return
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                raise SparkError("sdk_not_ready", "SDK stayed disconnected after Connect")
            _time.sleep(min(0.05, remaining))
            self._check_events()

    def _refusal_code(self):
        """Fixed codes for the callbacks that explain a refused Login, nothing else.

        The SDK reports most refusals as free text (index 100000), which can
        hold the account, so only known SDK phrases are turned into codes.
        """
        codes = []
        deadline = _time.monotonic() + min(self._timeout, 3.0)
        while len(codes) < 4 and _time.monotonic() < deadline:
            try:
                mark, index, name, value = self._events.get(timeout=max(0.0, deadline - _time.monotonic()))
            except queue.Empty:
                break
            code = None
            if mark == 1 and name == "Login":
                raw = str(getattr(getattr(value, "LoginStatus", None), "MsgCode", ""))
                if raw not in LOGIN_OK:
                    code = raw if RTN_CODE.fullmatch(raw) else "unknown_rtn"
                    content = getattr(getattr(value, "LoginStatus", None), "MsgContent", None)
                    self.refusal_texts.append(str(content)[:300])
                    key = server_message_key(content)
                    code += f"_msg{key}" if key is not None else "_msg_other"
            elif mark == 0 and name == "" and index in OPEN_FAILURES:
                code = OPEN_FAILURES[index]
            elif mark == 1 and name == "" and index in LOGIN_FAILURES:
                code = LOGIN_FAILURES[index]
            elif mark == 1 and name == "" and index == SDK_MESSAGE and isinstance(value, str):
                self.refusal_texts.append(value[:300])
                code = next((known for phrase, known in LOGIN_MESSAGES if phrase in value), "other_message")
            if code and code not in codes:
                codes.append(code)
            if code and mark == 1 and name == "Login":
                break  # A refusing server reply is the last callback of a refused login.
        return "login_rejected" + "".join("_" + code for code in codes)

    def _login(self):
        s = self.settings
        if s.pfx_path and self._pfx_check is not None:
            problem = self._pfx_check(s.pfx_path, s.pfx_password)
            if problem:
                raise SparkError(problem)
        accepted = (self._trader.Login(s.pfx_path, s.pfx_password, s.account, s.password)
                    if s.pfx_path else self._trader.Login(s.account, s.password))
        if accepted is False:
            raise SparkError(self._refusal_code(), "SDK refused the login call")

        def failure(event):
            reason = self._connection_failure(event)
            if reason:
                return reason
            mark, index, name, value = event
            if mark == 1 and name == "Login":
                code = str(getattr(getattr(value, "LoginStatus", None), "MsgCode", ""))
                if code in LOGIN_OK:
                    return None
                self.refusal_texts.append(str(getattr(getattr(value, "LoginStatus", None), "MsgContent", None))[:300])
                return f"login_failed_{code if RTN_CODE.fullmatch(code) else 'unknown'}"
            if mark == 1 and name == "" and index == SDK_MESSAGE and isinstance(value, str):
                self.refusal_texts.append(value[:300])
            if mark == 1 and name == "" and index in LOGIN_FAILURES:
                return LOGIN_FAILURES[index]
            return None

        # The reply carries the customer name and national ID: never stored.
        self._await(lambda e: e[0] == 1 and e[2] == "Login", failure, "login")
        self._keep_values = False
        self.refusal_texts = []  # Login succeeded: nothing to diagnose.
        self._state = "logged_in"
        self._check_events()  # A suspension may arrive right behind the login reply.

    def _drop_events(self):
        while True:
            try:
                self._events.get_nowait()
            except queue.Empty:
                return

    def close(self):
        """Release the connection. Returns the names of cleanup steps that failed."""
        with self._lock:
            return self._close()

    def _close(self):
        self._keep_values = False
        self._drop_events()
        trader, self._trader = self._trader, None
        was_logged_in = self._state == "logged_in"
        self._state = "closed"
        failed = []
        if trader is None:
            self._remove_logs(failed)
            self.cleanup_failures.extend(failed)
            return failed
        if self._handler is not None:
            try:
                trader.OnResponse -= self._handler
            except Exception:
                failed.append("unsubscribe")
        for step in ("LogOut", "Close", "Dispose"):
            if step == "LogOut" and not was_logged_in:
                continue
            try:
                getattr(trader, step)()
            except Exception:
                failed.append(step)
        self._handler = None
        self._drop_events()
        self._remove_logs(failed)
        self.cleanup_failures.extend(failed)
        return failed

    def _remove_logs(self, failed):
        if self._owns_log_dir and os.path.exists(self._log_dir):
            try:
                shutil.rmtree(self._log_dir)
            except OSError:
                failed.append("log_dir")

    def _check_events(self):
        """Drain callbacks; a disconnect, logout, limit or suspension ends the session."""
        while True:
            try:
                mark, index, name, _ = self._events.get_nowait()
            except queue.Empty:
                return
            reason = OPEN_FAILURES.get(index) if mark == 0 else (
                LOGIN_FAILURES.get(index) if mark == 1 and name == "" else None)
            if reason:
                self.close()
                raise SparkError(reason, "after login")

    def _call(self, name, *args):
        if name not in QUERIES:
            raise PermissionError(f"{name} is not a registered read-only SPARK query")
        method, kind, _ = QUERIES[name]
        if kind != "any" and kind != self.settings.kind:
            raise SparkError("wrong_account_kind", f"{name} needs a {kind} account")
        with self._lock:
            if self._state != "logged_in" or self._trader is None:
                raise SparkError("not_logged_in")
            self._check_events()
            self._limiter.wait(method)
            self._check_events()  # Events may arrive while waiting for the rate limit.
            try:
                reply = getattr(self._trader, method)(*args)
                success = reply is not None and reply.Success is True
                value = reply.objValue if success else None
            except Exception as exc:
                # Any query failure ends the session; there is no automatic re-login.
                self.close()
                raise SparkError("query_failed", f"{name} {type(exc).__name__}") from None
            if not success:
                self.close()
                raise SparkError("query_failed", name)
            if value is None:
                self.close()
                raise SparkError("malformed_reply", f"{name} returned no object")
            self._check_events()
        return value

    def _market(self, name):
        return getattr(self._sdk.enumMarketType, name)

    def _lang(self):
        return self._sdk.enumLangType.UTF8

    def _instrument_list(self, item_type, symbols, limit):
        symbols = sorted(set(symbols))
        if not 0 < len(symbols) <= limit:
            raise ValueError(f"symbol count must be 1..{limit}")
        items = self._list[item_type]()
        for symbol in symbols:
            market, code = split_symbol(symbol)
            item = item_type()
            item.MarketType = self._market(market)
            item.StockCode = code
            items.Add(item)
        return symbols, items

    # Market data -----------------------------------------------------------
    def kline(self, symbol, period, start, end):
        """Return ``(bars, rejected)`` for one symbol, splitting long ranges."""
        market, code = split_symbol(symbol)
        if period not in PERIODS:
            raise ValueError("unknown K-line period")
        member = getattr(self._sdk.KLineType, PERIODS[period][0])
        merged, rejected = {}, 0
        for first, last in kline_windows(period, start, end, today=self._now().date()):
            value = self._call("kline", self.settings.account, member, self._market(market), code,
                               _slash(first), _slash(last), self._lang())
            bars, dropped = parse_kline(value, symbol, period, first=first, last=last)
            rejected += dropped
            for bar in bars:
                if bar["time"] in merged and merged[bar["time"]] != bar:
                    raise SparkError("conflicting_bars")
                merged[bar["time"]] = bar
        return [merged[key] for key in sorted(merged)], rejected

    def watchlist(self, symbols):
        """Return ``({symbol: snapshot}, rejected)`` for up to 600 symbols."""
        symbols, quotes = self._instrument_list(self._sdk.Quote, symbols, MAX_WATCHLIST)
        value = self._call("watchlist", self.settings.account, quotes, self._lang(), False)
        return parse_watchlist(value, symbols, now=self._now())

    def stock_information(self, symbols):
        _, items = self._instrument_list(self._sdk.StkInfo, symbols, MAX_INFO)
        return to_plain(self._call("stock_information", self.settings.account, items, self._lang()))

    def tick_detail(self, symbol, *, last_count=20, start="09:00:00", end="13:30:00", by_range=False):
        market, code = split_symbol(symbol)
        if not (CLOCK.fullmatch(start) and CLOCK.fullmatch(end)) or not 0 < int(last_count) <= 1000:
            raise ValueError("invalid tick query")
        select = getattr(self._sdk.enumStkTickSelectType, "區間查詢" if by_range else "最後筆數")
        return to_plain(self._call("tick_detail", self.settings.account, self._market(market), code,
                                   select, start, end, int(last_count), self._lang()))

    def classify_price(self, symbol):
        market, code = split_symbol(symbol)
        return to_plain(self._call("classify_price", self.settings.account, self._market(market), code, self._lang()))

    def quote_list(self):
        return to_plain(self._call("quote_list", self.settings.account))

    # Account (read-only) ---------------------------------------------------
    def user_permission(self):
        return to_plain(self._call("user_permission", self.settings.account, self._lang()))

    def order_trade_report(self, *, hide_cancelled=False):
        return to_plain(self._call("order_trade_report", bool(hide_cancelled), self.settings.account, self._lang()))

    def real_report(self, merged=False):
        name = "real_report_merge" if merged else "real_report"
        return to_plain(self._call(name, self.settings.account, self._lang()))

    def store_summary(self):
        return to_plain(self._call("store_summary", self.settings.account, self._lang()))

    def unrealized_detail(self, symbol):
        market, code = split_symbol(symbol)
        return to_plain(self._call("unrealized_detail", self.settings.account, self._market(market), code, self._lang()))

    def realized_gain_loss(self, start, end):
        if _slash(start) and start > end:
            raise ValueError("invalid date range")
        return to_plain(self._call("realized_gain_loss", self.settings.account, _slash(start), _slash(end), self._lang()))

    def transaction_outlay(self):
        return to_plain(self._call("transaction_outlay", self.settings.account, self._lang()))

    def bank_balance(self):
        return to_plain(self._call("bank_balance", self.settings.account, self._lang()))

    def prefunded_margin(self, currency="TWD"):
        if currency not in CURRENCIES:
            raise ValueError("unsupported currency")
        return to_plain(self._call("prefunded_margin", self.settings.account, currency, self._lang()))

    def stock_earmark(self):
        return to_plain(self._call("stock_earmark", self.settings.account, self._lang()))

    def condition_strategy(self, strategy_type=6, code=""):
        if int(strategy_type) not in range(1, 7):
            raise ValueError("invalid strategy type")
        return to_plain(self._call("condition_strategy", self.settings.account, int(strategy_type), _code(code),
                                   self._lang()))

    def condition_strategy_history(self, start, end, strategy_type=6, code=""):
        if int(strategy_type) not in range(1, 7) or _slash(start) and start > end:
            raise ValueError("invalid strategy query")
        return to_plain(self._call("condition_strategy_history", self.settings.account, int(strategy_type),
                                   _code(code), _slash(start), _slash(end), self._lang()))

    # Futures account (read-only) -------------------------------------------
    def fut_store_summary(self, overseas=False):
        name = "ov_fut_store_summary" if overseas else "fut_store_summary"
        return to_plain(self._call(name, self.settings.account, self._lang()))

    def fut_interest_store(self, detail=False, currency="TWD"):
        if currency not in CURRENCIES:
            raise ValueError("unsupported currency")
        return to_plain(self._call("fut_interest_store", self.settings.account, "2" if detail else "1", currency,
                                   self._lang()))

    def fut_deposit_optimum(self):
        return to_plain(self._call("fut_deposit_optimum", self.settings.account, self._lang()))

    def fut_spread_store(self):
        return to_plain(self._call("fut_spread_store", self.settings.account, self._lang()))

    # Orders (the only SDK calls here that change anything) ------------------
    def place_stock_order(self, request, *, limits, usage, instrument, trading_day, market="TW",
                          original=None, confirmed=frozenset(), guard=None):
        """Send one new or cancel stock order after validating it here.

        The price band for a new order comes from this session's own watchlist
        snapshot, not from the caller. Returns ``OrderOutcome``. Never raises
        for an SDK or broker failure and never retries: anything that is not a
        clear, complete acceptance is ``unknown`` and must be reconciled from
        the broker's report.

        Limits for new orders always come from this process's environment
        (``SPARK_MAX_*`` for buys, all required; ``SPARK_MAX_SELL_*`` for sells), whatever
        the caller passes. ``guard`` is called right
        before the SDK call, after any rate-limit wait; when it returns False,
        ``OrderHalted`` is raised and nothing is sent.
        """
        from decimal import Decimal, InvalidOperation
        from app.providers import yuanta_spark_orders as so

        def enabled():
            return self._allow_orders and os.environ.get("YUANTA_SPARK_ALLOW_PROD_ORDERS", "").strip() == "true"
        if not enabled():
            raise PermissionError("orders are not enabled for this session")
        if request.action not in ("new", "cancel"):
            raise PermissionError("only new and cancel orders are supported")
        if self.settings.kind != "stock":
            raise SparkError("wrong_account_kind")
        band = None
        if request.action == "new":
            symbol = f"{request.symbol}.{'TWO' if market == 'TWO' else 'TW'}"
            try:
                quotes, _ = self.watchlist([symbol])
            except Exception:  # Before the order call: nothing was sent.
                raise so.OrderNotSent("quote_unavailable") from None
            snap = quotes.get(symbol) or {}
            try:
                band = so.PriceBand(request.symbol, self._now().date(), Decimal(str(snap.get("limit_down"))),
                                    Decimal(str(snap.get("limit_up"))))
            except (InvalidOperation, ValueError, TypeError):
                raise so.OrderRejected("stale_price_band") from None
            if not (band.down.is_finite() and band.up.is_finite() and Decimal("0") < band.down < band.up):
                raise so.OrderRejected("stale_price_band")
        if guard is None:
            raise PermissionError("an order needs the caller's last check")
        # Limits for new orders always come from this process's environment, never the caller:
        # buys need every limit set; sells use the sell limits, or the caller's position caps
        # when none is set (see so.sell_limits_from_env).
        if request.action == "new" and request.side == "buy":
            limits = so.OrderLimits.required_from_env(os.environ)
        elif request.action == "new":
            _, limits = so.sell_limits_from_env(os.environ)
        fields, _ = so.validate(request, limits=limits, band=band, usage=usage, now=self._now(),
                                account=self.settings.account, instrument=instrument, trading_day=trading_day,
                                original=original, production=self.settings.environment == "PROD",
                                confirmed=confirmed)
        # Every failure up to the order call below is "not sent": it must not count toward the
        # day's limits or wait for a report that can never come. Only the call itself is unknown.
        try:
            order = self._sdk.StockOrder()
            order.Identify = 1
            for name, value in fields.items():
                setattr(order, name, value)
            orders = self._list[self._sdk.StockOrder]()
            orders.Add(order)
        except Exception:
            raise so.OrderNotSent("prepare_failed") from None
        with self._lock:
            if self._state != "logged_in" or self._trader is None:
                raise so.OrderNotSent("not_logged_in")
            try:
                self._check_events()
                self._limiter.wait(ORDER_METHOD)
                self._check_events()  # A disconnect while waiting ends the session before anything is sent.
            except SparkError as exc:
                raise so.OrderNotSent(exc.code or "session_lost") from None  # Fixed SDK phrases, safe to log.
            except Exception:
                raise so.OrderNotSent("session_lost") from None
            if not enabled():
                raise PermissionError("orders are not enabled for this session")
            try:
                allowed = guard()
            except (so.OrderRejected, so.OrderHalted, PermissionError):
                raise
            except Exception:  # E.g. the ledger read failed: nothing was sent.
                raise so.OrderNotSent("guard_failed") from None
            if not allowed:
                raise so.OrderHalted()
            try:
                send, lang = getattr(self._trader, ORDER_METHOD), self._lang()
            except Exception:
                raise so.OrderNotSent("prepare_failed") from None
            try:
                reply = send(self.settings.account, orders, lang)
            except Exception as exc:  # The order may or may not have reached the broker.
                return OrderOutcome("unknown", "sdk_error")
        return parse_order_reply(reply)


@dataclass(frozen=True)
class OrderOutcome:
    """accepted (order_no set), rejected (broker said no, complete reply) or unknown."""
    state: str
    code: str = ""
    order_no: str = ""


ORDER_METHOD = "SendStockOrderSync"
ORDER_NO = re.compile(r"^[0-9A-Za-z]{5,6}$")
ERR_NO = re.compile(r"^[0-9A-Za-z]{1,8}$")


def parse_order_reply(reply):
    """Classify a SendStockOrderSync reply without keeping any broker text."""
    try:
        if reply is None or reply.Success is not True or reply.objValue is None:
            return OrderOutcome("unknown", "reply_failed")
        result = reply.objValue
        status = result.ResultCount
        rows = list(result.ResultList or [])
        msg_code = str(status.MsgCode or "").strip()
        if msg_code != "0001" or len(rows) != 1:
            return OrderOutcome("unknown", "status_" + (msg_code if ERR_NO.fullmatch(msg_code) else "bad"))
        row = rows[0]
        reply_code = int(row.ReplyCode)
        order_no = str(row.OrderNO or "").strip()
        err_no = str(row.ErrNO or "").strip()
        if reply_code == 0 and ORDER_NO.fullmatch(order_no):
            return OrderOutcome("accepted", "", order_no)
        if reply_code != 0 and ERR_NO.fullmatch(err_no):
            return OrderOutcome("rejected", "err_" + err_no)
        return OrderOutcome("unknown", "reply_incomplete")
    except Exception:
        return OrderOutcome("unknown", "reply_unreadable")
