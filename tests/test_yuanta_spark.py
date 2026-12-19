import pathlib
import base64
import json
import os
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
from unittest.mock import patch

from app.providers import yuanta_spark as ys
from app.services.freshness import TAIPEI
from jobs import spark_probe
from scripts import spark_unpack

TODAY = date(2026, 12, 11)
NOW = datetime(2026, 12, 11, 14, 0, tzinfo=TAIPEI)
ACCOUNT = "S00001234567"  # Fictitious.


@pytest.fixture
def pfx(tmp_path):
    path = tmp_path / "client.pfx"
    path.write_bytes(b"cert")
    return str(path)


def env(pfx, **extra):
    values = {"YUANTA_SPARK_SDK_DIR": "/opt/spark", "YUANTA_SPARK_ACCOUNT": ACCOUNT,
              "YUANTA_SPARK_PASSWORD": "pw", "YUANTA_SPARK_PFX_PATH": pfx, "YUANTA_SPARK_PFX_PASSWORD": "pp"}
    values.update(extra)
    return values


# Settings -------------------------------------------------------------------
def test_settings_hide_secrets_and_validate(pfx):
    settings = ys.SparkSettings.from_env(env(pfx))
    text = repr(settings)
    assert ACCOUNT not in text and "pw" not in text and pfx not in text
    assert settings.environment == "PROD" and settings.kind == "stock"
    assert ys.SparkSettings.from_env(env(pfx, YUANTA_SPARK_ACCOUNT="FF021000P001234567")).kind == "futures"
    lettered = ys.SparkSettings.from_env(env(pfx, YUANTA_SPARK_ACCOUNT=" S981r1691656 "))
    assert lettered.account == "S981r1691656" and lettered.kind == "stock"
    assert ys.SparkSettings.from_env(env(pfx, YUANTA_SPARK_ACCOUNT="S981R1691656")).account == "S981R1691656"


@pytest.mark.parametrize("change,code", [
    ({"YUANTA_SPARK_PASSWORD": ""}, "not_configured"),
    ({"YUANTA_SPARK_ACCOUNT": "S1234"}, "invalid_account_format"),
    ({"YUANTA_SPARK_ACCOUNT": "981R1691656"}, "invalid_account_format"),
    ({"YUANTA_SPARK_ACCOUNT": "S981R-1691656"}, "invalid_account_format"),
    ({"YUANTA_SPARK_ACCOUNT": "S٩٨٨٧٥٠٠٥٠٩١"}, "invalid_account_format"),
    ({"YUANTA_SPARK_ENV": "TEST"}, "invalid_environment"),
    ({"YUANTA_SPARK_SDK_DIR": "relative/dir"}, "not_configured"),
    ({"YUANTA_SPARK_PFX_PASSWORD": ""}, "not_configured"),
    ({"YUANTA_SPARK_PFX_PATH": "/nonexistent/x.pfx"}, "invalid_certificate"),
])
def test_settings_reject_bad_config(pfx, change, code):
    with pytest.raises(ys.SparkError) as caught:
        ys.SparkSettings.from_env(env(pfx, **change))
    assert caught.value.code == code


def test_pfx_from_base64_is_private_and_removed():
    raw = b"\x30\x82binary-cert"
    with ys.pfx_from_env({"YUANTA_SPARK_PFX_B64": base64.b64encode(raw).decode()}) as path:
        assert os.path.isabs(path)
        assert pathlib.Path(path).read_bytes() == raw
        assert os.stat(path).st_mode & 0o777 == 0o600
    assert not os.path.exists(path) and not os.path.exists(os.path.dirname(path))
    with pytest.raises(ys.SparkError):
        with ys.pfx_from_env({"YUANTA_SPARK_PFX_B64": "not base64!"}):
            pass
    with ys.pfx_from_env({}) as path:
        assert path == ""


# Symbols and windows ----------------------------------------------------------
def test_split_symbol():
    assert ys.split_symbol("2330.TW") == ("TWSE", "2330")
    assert ys.split_symbol("6488.TWO") == ("TWOTC", "6488")
    for bad in ("2330", "AAPL", "2330.TWX", "２３３０.TW", None):
        with pytest.raises(ValueError):
            ys.split_symbol(bad)


def test_kline_windows_respect_limits():
    assert ys.kline_windows("1m", TODAY - timedelta(days=2), TODAY, today=TODAY) == [
        (TODAY - timedelta(days=2),) * 2, (TODAY - timedelta(days=1),) * 2, (TODAY, TODAY)]
    windows = ys.kline_windows("1d", date(2024, 1, 1), TODAY, today=TODAY)
    assert windows[0] == (date(2024, 1, 1), date(2024, 12, 31)) and windows[-1][1] == TODAY
    assert all(b - a < timedelta(days=366) for a, b in windows)
    five = ys.kline_windows("5m", TODAY - timedelta(days=9), TODAY, today=TODAY)
    assert [b - a for a, b in five] == [timedelta(days=4)] * 2
    with pytest.raises(ValueError):
        ys.kline_windows("1m", TODAY - timedelta(days=21), TODAY, today=TODAY)
    with pytest.raises(ValueError):
        ys.kline_windows("1d", date(2016, 12, 10), TODAY, today=TODAY)
    with pytest.raises(ValueError):
        ys.kline_windows("1d", TODAY, TODAY + timedelta(days=1), today=TODAY)
    with pytest.raises(ValueError):
        ys.kline_windows("2h", TODAY, TODAY, today=TODAY)


# Parsers ----------------------------------------------------------------------
def bar(day, o=10, h=11, l=9, c=10.5, vol=1000, hour=0):
    return NS(TimeStamp=datetime(day.year, day.month, day.day, hour), OpenPrice=o, HighPrice=h,
              LowPrice=l, ClosePrice=c, DealVol=vol)


def kline_result(rows, code="2330", market="TWSE"):
    return NS(StockCode=code, MarketNo=market, KLineList=rows)


def test_parse_kline_validates_bars():
    rows = [bar(TODAY), bar(TODAY - timedelta(days=1)), bar(TODAY, o=12, h=11),  # high < open
            bar(TODAY, c=float("nan")), bar(TODAY, vol=-1), bar(TODAY, vol=1.5), bar(TODAY, l=0)]
    rows.pop(2)
    bars, rejected = ys.parse_kline(kline_result(rows), "2330.TW", "1d", first=TODAY - timedelta(days=5), last=TODAY)
    assert [b["time"] for b in bars] == [str(TODAY - timedelta(days=1)), str(TODAY)]
    assert bars[0] == {"time": str(TODAY - timedelta(days=1)), "open": 10.0, "high": 11.0, "low": 9.0,
                       "close": 10.5, "volume_raw": 1000}
    assert rejected == 4


def test_parse_kline_rejects_wrong_symbol_range_and_conflicts():
    with pytest.raises(ys.SparkError, match="symbol_mismatch"):
        ys.parse_kline(kline_result([], code="2317"), "2330.TW", "1d")
    with pytest.raises(ys.SparkError, match="symbol_mismatch"):
        ys.parse_kline(kline_result([], market="TWOTC"), "2330.TW", "1d")
    with pytest.raises(ys.SparkError, match="malformed_reply"):
        ys.parse_kline(None, "2330.TW", "1d")
    with pytest.raises(ys.SparkError, match="bar_out_of_range"):
        ys.parse_kline(kline_result([bar(TODAY)]), "2330.TW", "1d", first=TODAY - timedelta(days=3),
                       last=TODAY - timedelta(days=1))
    with pytest.raises(ys.SparkError, match="conflicting_bars"):
        ys.parse_kline(kline_result([bar(TODAY), bar(TODAY, c=10.7)]), "2330.TW", "1d")


def test_parse_kline_intraday_keys_and_utc_kind():
    utc = NS(Year=2026, Month=12, Day=11, Hour=1, Minute=1, Second=0, Millisecond=0, Kind="Utc")
    row = NS(TimeStamp=utc, OpenPrice=1, HighPrice=1, LowPrice=1, ClosePrice=1, DealVol=0)
    bars, _ = ys.parse_kline(kline_result([row]), "2330.TW", "1m", first=TODAY, last=TODAY)
    assert bars[0]["time"] == "2026-12-11T09:01:00+08:00"


def quote_row(code="2330", market="TWSE", **values):
    base = dict(MarketNo=market, StkCode=code, StkName="台積電", TotalVol=1234, OpenPrice=1000, HighPrice=1010,
                LowPrice=990, DealPrice=1005, BuyPrice=1004, SellPrice=1005, YstPrice=1000,
                UpStopPrice=1100, DownStopPrice=900, Time=datetime(2026, 12, 11, 13, 30))
    base.update(values)
    return NS(**base)


def test_parse_watchlist():
    rows = [quote_row(), quote_row(code="6488", market="TWOTC", DealPrice=0), quote_row(code="9999"),
            quote_row(code="2317", HighPrice=1), quote_row(code="1101", Time=datetime(2026, 12, 11, 15))]
    snaps, rejected = ys.parse_watchlist(NS(QueryWatchList=rows), ["2330.TW", "6488.TWO", "2317.TW", "1101.TW"],
                                         now=NOW)
    assert set(snaps) == {"2330.TW", "6488.TWO"}
    assert snaps["2330.TW"]["last"] == 1005.0 and snaps["2330.TW"]["source"] == "yuanta_spark"
    assert snaps["6488.TWO"]["last"] is None
    assert snaps["2330.TW"]["quote_time"] == "2026-12-11T13:30:00+08:00"
    assert rejected == 3
    with pytest.raises(ys.SparkError, match="duplicate_symbol"):
        ys.parse_watchlist(NS(QueryWatchList=[quote_row(), quote_row()]), ["2330.TW"], now=NOW)


def test_to_plain_and_shape_have_no_values_in_shape():
    plain = ys.to_plain(NS(Status=NS(MsgCode="0001"), Rows=[NS(Qty=1, Px=1.5, At=datetime(2026, 1, 1))], _x=1))
    assert plain == {"Status": {"MsgCode": "0001"}, "Rows": [{"Qty": 1, "Px": 1.5, "At": "2026-01-01T00:00:00+08:00"}]}
    assert ys.shape(plain) == {"fields": 2, "lists": {"Rows": 1}}
    with pytest.raises(ys.SparkError, match="malformed_reply"):
        ys.to_plain(NS(x=float("inf")))


def test_rate_limiter_spaces_calls():
    now, slept = [0.0], []
    limiter = ys.RateLimiter({"f": 1.0}, clock=lambda: now[0], sleep=lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)))
    limiter.wait("f")
    now[0] += 0.3
    limiter.wait("f")
    assert slept == [pytest.approx(0.7)]


# Session with a fake SDK ------------------------------------------------------
class Enum:
    def __init__(self, *names):
        for name in names:
            setattr(self, name, name)


class FakeList(list):
    def Add(self, item):
        self.append(item)


class FakeTrader:
    def __init__(self, sdk, log_dir):
        self.sdk, self.log_dir, self.calls, self.handlers = sdk, log_dir, [], []
        sdk.traders.append(self)
        self.OnResponse = self

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        self.handlers.remove(handler)
        return self

    def emit(self, mark, index, name, value):
        for handler in list(self.handlers):
            handler(mark, index, name, None, value)

    def Open(self, mode):
        self.calls.append(("Open", mode))
        for event in self.sdk.open_events:
            self.emit(*event)

    def Login(self, *args):
        self.calls.append(("Login", len(args)))
        self.emit(1, 0, "Login", NS(LoginStatus=NS(MsgCode=self.sdk.login_code), LoginList=["secret name/ID"]))
        return True

    def LogOut(self):
        self.calls.append(("LogOut",))

    def Close(self):
        self.calls.append(("Close",))

    def Dispose(self):
        self.calls.append(("Dispose",))

    def __getattr__(self, name):
        if name in ys.QUERY_METHODS or name == ys.ORDER_METHOD:
            def call(*args):
                self.calls.append((name, args))
                return self.sdk.replies[name](*args)
            return call
        raise AttributeError(name)


def make_sdk(**overrides):
    sdk = NS(traders=[], open_events=[(0, 1, "", "Connect")], login_code="0001", replies={},
             enumEnvironmentMode=Enum("PROD", "UAT"), enumMarketType=Enum("TWSE", "TWOTC"),
             enumLangType=Enum("UTF8"), KLineType=Enum(*(v[0] for v in ys.PERIODS.values())),
             enumStkTickSelectType=Enum("區間查詢", "最後筆數"),
             Quote=lambda: NS(), StkInfo=lambda: NS(), StockOrder=lambda: NS(), OnResponseEventHandler=lambda f: f)
    sdk.YuantaSparkAPITrader = lambda log_dir: FakeTrader(sdk, log_dir)
    sdk.__dict__.update(overrides)
    return sdk


class Lists:
    def __getitem__(self, item_type):
        return FakeList


def session_for(pfx, sdk, **settings_env):
    settings = ys.SparkSettings.from_env(env(pfx, **settings_env))
    return ys.SparkSession(settings, sdk=sdk, list_type=Lists(), timeout=1, clock=lambda: NOW,
                           limiter=ys.RateLimiter({m: 0 for m in ys.QUERY_METHODS}))


def ok(value):
    return lambda *args: NS(Success=True, objValue=value, ErrorMessage="")


def test_session_login_kline_and_close(pfx):
    sdk = make_sdk()
    sdk.replies["GetKLineSync"] = lambda *a: NS(Success=True, ErrorMessage="", objValue=kline_result(
        [bar(TODAY - timedelta(days=1)), bar(TODAY)]))
    with session_for(pfx, sdk) as session:
        assert session.state == "logged_in"
        bars, rejected = session.kline("2330.TW", "1d", TODAY - timedelta(days=3), TODAY)
    trader = sdk.traders[0]
    assert len(bars) == 2 and rejected == 0
    assert ("Login", 4) in trader.calls  # Linux login: pfx, pfx password, account, password.
    assert [c[0] for c in trader.calls[-3:]] == ["LogOut", "Close", "Dispose"]
    method, args = trader.calls[2]
    assert method == "GetKLineSync" and args[0] == ACCOUNT and args[1] == "日線" and args[2] == "TWSE"
    assert args[4:6] == ("2026/12/08", "2026/12/11")
    assert trader.handlers == [] and session.state == "closed"


@pytest.mark.parametrize("events,code", [
    ([(0, 3, "", "net")], "network_error"),
    ([(0, 4, "", "update")], "sdk_update_required"),
    ([(0, 0, "", "[開啟連線] 無法取得服務主機設定檔")], "open_failed"),
    ([], "timeout"),
])
def test_open_failures_close_session(pfx, events, code):
    sdk = make_sdk(open_events=events)
    session = session_for(pfx, sdk)
    with pytest.raises(ys.SparkError) as caught:
        with session:
            pass
    assert caught.value.code == code and session.state == "closed"
    assert not any(c[0] == "Login" for c in sdk.traders[0].calls)


def test_login_failure_is_not_retried_and_hides_reply(pfx):
    sdk = make_sdk(login_code="0102")
    session = session_for(pfx, sdk)
    with pytest.raises(ys.SparkError) as caught:
        with session:
            pass
    assert caught.value.code == "login_failed_0102"
    assert "secret" not in str(caught.value)
    calls = [c[0] for c in sdk.traders[0].calls]
    assert calls.count("Login") == 1 and "LogOut" not in calls and calls[-2:] == ["Close", "Dispose"]
    with pytest.raises(ys.SparkError, match="session_reused"):
        session.__enter__()


def test_only_registered_read_only_queries(pfx):
    sdk = make_sdk()
    with session_for(pfx, sdk) as session:
        for forbidden in ("SendStockOrder", "SendStockOrderSync", "SendPrefundedMargin", "DeleteAlgoCOOdrStrategy"):
            with pytest.raises(PermissionError):
                session._call(forbidden)
        with pytest.raises(ys.SparkError, match="wrong_account_kind"):
            session.fut_store_summary()
    assert not any(c[0].startswith(("Send", "Delete")) for c in sdk.traders[0].calls)
    assert not any(name.startswith(("Send", "Delete", "Subscribe", "AddDel")) for name in ys.QUERY_METHODS)


def test_query_failure_closes_session(pfx):
    sdk = make_sdk()
    sdk.replies["GetStoreSummarySync"] = lambda *a: NS(Success=False, objValue=None, ErrorMessage="帳號 S00001234567")
    session = session_for(pfx, sdk)
    with session:
        with pytest.raises(ys.SparkError) as caught:
            session.store_summary()
        assert ACCOUNT not in str(caught.value) and session.state == "closed"
        with pytest.raises(ys.SparkError, match="not_logged_in"):
            session.bank_balance()


def test_account_queries_build_documented_arguments(pfx):
    sdk = make_sdk()
    for method in ys.QUERY_METHODS:
        sdk.replies[method] = ok(NS(Rows=[NS(A=1)]))
    with session_for(pfx, sdk) as session:
        session.order_trade_report(hide_cancelled=True)
        session.realized_gain_loss(date(2026, 1, 1), TODAY)
        session.prefunded_margin("TWD")
        session.condition_strategy(6, "")
        session.tick_detail("2330.TW", last_count=5)
        assert session.store_summary() == {"Rows": [{"A": 1}]}
        with pytest.raises(ValueError):
            session.prefunded_margin("XXX")
        with pytest.raises(ValueError):
            session.condition_strategy(9)
    calls = {name: args for name, *rest in sdk.traders[0].calls for args in rest}
    assert calls["GetOrderTradeReportSync"] == (True, ACCOUNT, "UTF8")
    assert calls["GetHisRealizedGainLossSync"] == (ACCOUNT, "2026/01/01", "2026/12/11", "UTF8")
    assert calls["GetPrefundedMarginSync"] == (ACCOUNT, "TWD", "UTF8")
    assert calls["GetStkTickDetailSync"] == (ACCOUNT, "TWSE", "2330", "最後筆數", "09:00:00", "13:30:00", 5, "UTF8")


def test_watchlist_builds_quotes(pfx):
    sdk = make_sdk()
    sdk.replies["GetWatchListAllSync"] = lambda account, quotes, lang, ignore: NS(
        Success=True, ErrorMessage="", objValue=NS(QueryWatchList=[quote_row()]))
    with session_for(pfx, sdk) as session:
        snaps, rejected = session.watchlist(["2330.TW"])
        with pytest.raises(ValueError):
            session.watchlist([])
    assert list(snaps) == ["2330.TW"] and rejected == 0
    _, args = sdk.traders[0].calls[2]
    assert [(q.MarketType, q.StockCode) for q in args[1]] == [("TWSE", "2330")] and args[3] is False


# Probe job --------------------------------------------------------------------
def test_probe_reports_counts_only(pfx):
    sdk = make_sdk()
    sdk.replies["GetKLineSync"] = lambda *a: NS(Success=True, ErrorMessage="", objValue=kline_result([bar(TODAY)]))
    sdk.replies["GetWatchListAllSync"] = lambda *a: NS(Success=True, ErrorMessage="",
                                                       objValue=NS(QueryWatchList=[quote_row()]))
    for name in ("GetUserPermissionSync", "GetStoreSummarySync", "GetOrderTradeReportSync",
                 "GetStkTransactionOutlaySync"):
        sdk.replies[name] = ok(NS(Rows=[NS(Balance=987654321, Account=ACCOUNT)]))
    factory = lambda settings, log_dir: ys.SparkSession(settings, sdk=sdk, list_type=Lists(), timeout=1,
                                                        clock=lambda: NOW, log_dir=log_dir,
                                                        limiter=ys.RateLimiter({m: 0 for m in ys.QUERY_METHODS}))
    result = spark_probe.probe(env(pfx), account_queries=True, session_factory=factory, today=TODAY)
    text = json.dumps(result, ensure_ascii=False)
    assert result["state"] == "ok" and result["checks"]["kline"]["latest_date"] == str(TODAY)
    assert result["checks"]["store_summary"] == {"ok": True, "fields": 1, "lists": {"Rows": 1}}
    assert ACCOUNT not in text and "987654321" not in text and "台積電" not in text
    assert not os.path.exists(sdk.traders[0].log_dir)


def test_probe_refuses_reruns_and_reports_error_codes(pfx):
    assert spark_probe.probe({"GITHUB_RUN_ATTEMPT": "2"})["error"] == "rerun_not_allowed"
    result = spark_probe.probe(env(pfx, YUANTA_SPARK_PASSWORD=""))
    assert result == {"state": "failed", "connected": False, "authenticated": False, "error": "not_configured"}
    sdk = make_sdk(login_code="0000")
    factory = lambda settings, log_dir: ys.SparkSession(settings, sdk=sdk, list_type=Lists(), timeout=1, log_dir=log_dir)
    assert spark_probe.probe(env(pfx), session_factory=factory)["error"] == "login_failed_0000"


# SDK unpacking ----------------------------------------------------------------
def make_zip(path, entries):
    import zipfile
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return spark_unpack.sha256(path)


def test_unpack_verifies_checksum_and_paths(tmp_path):
    good = tmp_path / "good.zip"
    digest = make_zip(good, [("YuantaSparkAPI_linux-x64_Python/YuantaSparkAPI.dll", b"dll"),
                             ("YuantaSparkAPI_linux-x64_Python/libx.so", b"so")])
    found = spark_unpack.unpack(str(good), digest, str(tmp_path / "out"))
    assert found.endswith("YuantaSparkAPI_linux-x64_Python")
    assert not os.path.exists(os.path.join(found, "libYuantaCGCrypt.so"))
    shipped = tmp_path / "shipped.zip"
    digest = make_zip(shipped, [("pkg/YuantaSparkAPI.dll", b"dll"), ("pkg/libCGCGCrypt.so", b"crypto")])
    found = spark_unpack.unpack(str(shipped), digest, str(tmp_path / "out4"))
    alias = os.path.join(found, "libYuantaCGCrypt.so")
    assert pathlib.Path(alias).read_bytes() == b"crypto" and not os.path.islink(alias)
    with pytest.raises(ValueError, match="checksum"):
        spark_unpack.unpack(str(good), "0" * 64, str(tmp_path / "out2"))
    evil = tmp_path / "evil.zip"
    digest = make_zip(evil, [("../escape.dll", b"x"), ("YuantaSparkAPI.dll", b"x")])
    with pytest.raises(ValueError, match="unsafe path"):
        spark_unpack.unpack(str(evil), digest, str(tmp_path / "out3"))
    assert not (tmp_path / "escape.dll").exists()


def test_session_deletes_its_own_log_folder(pfx):
    sdk = make_sdk()
    settings = ys.SparkSettings.from_env(env(pfx))
    session = ys.SparkSession(settings, sdk=sdk, list_type=Lists(), timeout=1)
    with session:
        folder = sdk.traders[0].log_dir
        assert os.path.isdir(folder)
    assert not os.path.exists(folder)


def test_disconnect_after_login_ends_session(pfx):
    sdk = make_sdk()
    sdk.replies["GetBankBalanceSync"] = ok(NS(Rows=[]))
    session = session_for(pfx, sdk)
    with session:
        sdk.traders[0].emit(0, 2, "", "Disconnect")
        with pytest.raises(ys.SparkError, match="disconnected"):
            session.bank_balance()
        assert session.state == "closed"
    assert not any(c[0] == "GetBankBalanceSync" for c in sdk.traders[0].calls)


def test_suspension_event_during_query_is_detected(pfx):
    sdk = make_sdk()

    def reply(*args):
        sdk.traders[0].emit(1, 14, "", "停權")
        return NS(Success=True, objValue=NS(Rows=[]), ErrorMessage="")

    sdk.replies["GetBankBalanceSync"] = reply
    with session_for(pfx, sdk) as session:
        with pytest.raises(ys.SparkError, match="suspended"):
            session.bank_balance()


def test_empty_object_and_oversized_replies_fail(pfx, monkeypatch):
    sdk = make_sdk()
    sdk.replies["GetStoreSummarySync"] = ok(None)
    with session_for(pfx, sdk) as session:
        with pytest.raises(ys.SparkError, match="malformed_reply"):
            session.store_summary()
    monkeypatch.setattr(ys, "MAX_ITEMS", 2)
    with pytest.raises(ys.SparkError, match="reply_too_large"):
        ys.to_plain(NS(Rows=[1, 2, 3]))
    nested = 1
    for _ in range(ys.MAX_DEPTH + 2):
        nested = NS(x=nested)
    with pytest.raises(ys.SparkError, match="reply_too_deep"):
        ys.to_plain(nested)


def test_weekly_bars_must_overlap_window():
    week_start = TODAY - timedelta(days=TODAY.weekday())
    first = week_start + timedelta(days=2)
    bars, _ = ys.parse_kline(kline_result([bar(week_start)]), "2330.TW", "1w", first=first, last=TODAY)
    assert len(bars) == 1
    with pytest.raises(ys.SparkError, match="bar_out_of_range"):
        ys.parse_kline(kline_result([bar(date(2020, 1, 6))]), "2330.TW", "1w", first=first, last=TODAY)


def test_quote_low_above_trade_is_rejected():
    snaps, rejected = ys.parse_watchlist(NS(QueryWatchList=[quote_row(LowPrice=1008)]), ["2330.TW"], now=NOW)
    assert snaps == {} and rejected == 1


METHOD_CALLS = {
    "stock_information": (("2330.TW", "6488.TWO"),), "classify_price": ("2330.TW",), "quote_list": (),
    "user_permission": (), "real_report": (), "store_summary": (), "unrealized_detail": ("2330.TW",),
    "transaction_outlay": (), "bank_balance": (), "stock_earmark": (),
    "condition_strategy_history": (date(2026, 12, 1), TODAY, 1, "2330"),
}


@pytest.mark.parametrize("name,args", sorted(METHOD_CALLS.items()))
def test_every_stock_query_wrapper_calls_its_registered_method(pfx, name, args):
    sdk = make_sdk()
    for method in ys.QUERY_METHODS:
        sdk.replies[method] = ok(NS(Rows=[]))
    with session_for(pfx, sdk) as session:
        assert getattr(session, name)(*args) == {"Rows": []}
    called = [c for c in sdk.traders[0].calls if c[0] in ys.QUERY_METHODS]
    assert len(called) == 1
    assert called[0][0] == ys.QUERIES[name][0]
    method_args = called[0][1]
    assert ACCOUNT in method_args


@pytest.mark.parametrize("name,args,expected", [
    ("fut_store_summary", (), ("GetFutStoreSummarySync", ("FF021000P001234567", "UTF8"))),
    ("fut_store_summary", (True,), ("GetOVFutStoreSummarySync", ("FF021000P001234567", "UTF8"))),
    ("fut_interest_store", (True, "USA"), ("GetFutInterestStoreSync", ("FF021000P001234567", "2", "USA", "UTF8"))),
    ("fut_deposit_optimum", (), ("GetFutDepositOptimumSync", ("FF021000P001234567", "UTF8"))),
    ("fut_spread_store", (), ("GetFutSprStoreSync", ("FF021000P001234567", "UTF8"))),
])
def test_futures_queries(pfx, name, args, expected):
    sdk = make_sdk()
    for method in ys.QUERY_METHODS:
        sdk.replies[method] = ok(NS(Rows=[]))
    with session_for(pfx, sdk, YUANTA_SPARK_ACCOUNT="FF021000P001234567") as session:
        getattr(session, name)(*args)
        with pytest.raises(ys.SparkError, match="wrong_account_kind"):
            session.store_summary()
    assert [c for c in sdk.traders[0].calls if c[0] in ys.QUERY_METHODS] == [expected]


def test_every_registered_query_has_a_wrapper():
    wrapped = set(METHOD_CALLS) | {"kline", "watchlist", "tick_detail", "order_trade_report", "real_report_merge",
                                   "realized_gain_loss", "prefunded_margin", "condition_strategy",
                                   "fut_store_summary", "ov_fut_store_summary", "fut_interest_store",
                                   "fut_deposit_optimum", "fut_spread_store"}
    assert wrapped == set(ys.QUERIES)
    assert all(method.startswith("Get") and method.endswith("Sync") for method in ys.QUERY_METHODS)


def test_probe_reports_cleanup_failures(pfx):
    sdk = make_sdk()
    sdk.replies["GetKLineSync"] = lambda *a: NS(Success=True, ErrorMessage="", objValue=kline_result([bar(TODAY)]))
    sdk.replies["GetWatchListAllSync"] = lambda *a: NS(Success=True, ErrorMessage="",
                                                       objValue=NS(QueryWatchList=[quote_row()]))
    original = sdk.YuantaSparkAPITrader

    def trader(log_dir):
        t = original(log_dir)
        t.Dispose = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
        return t

    sdk.YuantaSparkAPITrader = trader
    factory = lambda settings, log_dir: ys.SparkSession(settings, sdk=sdk, list_type=Lists(), timeout=1,
                                                        clock=lambda: NOW, log_dir=log_dir,
                                                        limiter=ys.RateLimiter({m: 0 for m in ys.QUERY_METHODS}))
    result = spark_probe.probe(env(pfx), session_factory=factory, today=TODAY)
    assert result["state"] == "partial" and result["cleanup_failed"] == ["Dispose"]


def test_silence_process_never_restores_output(capfd):
    import subprocess, sys as _sys
    code = ("import os,atexit;from jobs.spark_probe import silence_process;fd=silence_process();"
            "atexit.register(print,'late');print('during');os.write(fd,b'result\\n')")
    out = subprocess.run([_sys.executable, "-c", code], capture_output=True, text=True,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert out.stdout == "result\n" and out.stderr == ""


def test_event_during_rate_limit_wait_blocks_query(pfx):
    sdk = make_sdk()
    sdk.replies["GetBankBalanceSync"] = ok(NS(Rows=[]))
    settings = ys.SparkSettings.from_env(env(pfx))
    holder = {}

    class EventLimiter:
        def wait(self, method):
            holder["trader"].emit(1, 14, "", "停權")

    session = ys.SparkSession(settings, sdk=sdk, list_type=Lists(), timeout=1, limiter=EventLimiter())
    with session:
        holder["trader"] = sdk.traders[0]
        with pytest.raises(ys.SparkError, match="suspended"):
            session.bank_balance()
    assert not any(c[0] == "GetBankBalanceSync" for c in sdk.traders[0].calls)


@pytest.mark.parametrize("reply", [NS(Success=True), NS(objValue=1), "weird"])
def test_malformed_sdk_reply_closes_session(pfx, reply):
    sdk = make_sdk()
    sdk.replies["GetBankBalanceSync"] = lambda *a: reply
    session = session_for(pfx, sdk)
    with session:
        with pytest.raises(ys.SparkError, match="query_failed"):
            session.bank_balance()
        assert session.state == "closed"


def test_values_are_not_kept_after_login(pfx):
    sdk = make_sdk()
    session = session_for(pfx, sdk)
    with session:
        sdk.traders[0].emit(2, 99, "RR_RealReport", NS(Account=ACCOUNT))
        assert session._events.get_nowait()[3] is None
    assert session._events.empty()


def test_certificate_cleanup_failure_is_reported(monkeypatch):
    raw = base64.b64encode(b"cert").decode()
    real_rmtree, seen = ys.shutil.rmtree, []
    monkeypatch.setattr(ys.shutil, "rmtree", lambda path, **k: (seen.append(path), (_ for _ in ()).throw(OSError("busy"))))
    with pytest.raises(ys.SparkError, match="cleanup_failed"):
        with ys.pfx_from_env({"YUANTA_SPARK_PFX_B64": raw}):
            pass
    real_rmtree(seen[0])


def test_unpack_rejects_nul_in_names(tmp_path):
    import zipfile
    path = tmp_path / "nul.zip"
    with zipfile.ZipFile(path, "w") as archive:
        info = zipfile.ZipInfo("YuantaSparkAPI.dll")
        archive.writestr(info, b"x")
    data = path.read_bytes().replace(b"YuantaSparkAPI.dll", b"YuantaSparkAP\0.dll")
    path.write_bytes(data)
    with pytest.raises(ValueError, match="unsafe path"):
        spark_unpack.unpack(str(path), spark_unpack.sha256(path), str(tmp_path / "out"))


def test_suspension_right_after_login_is_not_dropped(pfx):
    sdk = make_sdk()
    original = FakeTrader.Login

    def login(self, *args):
        result = original(self, *args)
        self.emit(1, 14, "", "停權")
        return result

    sdk.YuantaSparkAPITrader = lambda log_dir: type("T", (FakeTrader,), {"Login": login})(sdk, log_dir)
    session = session_for(pfx, sdk)
    with pytest.raises(ys.SparkError, match="suspended"):
        with session:
            pass
    assert session.state == "closed"


def test_probe_keeps_cleanup_warnings_on_unexpected_errors(pfx, monkeypatch):
    def factory(settings, log_dir):
        raise RuntimeError("S00001234567 secret text")
    real_rmtree, seen = ys.shutil.rmtree, []
    raw = base64.b64encode(b"cert").decode()
    monkeypatch.setattr(ys.shutil, "rmtree", lambda path, **k: (seen.append(path), (_ for _ in ()).throw(OSError("busy"))))
    values = env(pfx, YUANTA_SPARK_PFX_PATH="", YUANTA_SPARK_PFX_B64=raw)
    result = spark_probe.probe(values, session_factory=factory)
    monkeypatch.undo()
    # rmtree is broken for the whole probe here, so its log folder is reported too.
    assert result["error"] == "RuntimeError" and result["cleanup_failed"] == ["log_dir", "pfx"]
    assert "secret" not in json.dumps(result)
    for folder in seen:  # Only the folders this test created.
        real_rmtree(folder)


def test_unknown_login_codes_are_not_echoed(pfx):
    sdk = make_sdk(login_code="S00001234567")
    with pytest.raises(ys.SparkError) as caught:
        with session_for(pfx, sdk):
            pass
    assert caught.value.code == "login_failed_unknown"


def test_disconnect_right_after_connect_stops_login(pfx):
    sdk = make_sdk(open_events=[(0, 1, "", "Connect"), (0, 2, "", "Disconnect")])
    session = session_for(pfx, sdk)
    with pytest.raises(ys.SparkError, match="disconnected"):
        with session:
            pass
    assert not any(c[0] == "Login" for c in sdk.traders[0].calls)


def test_monthly_bars_start_at_month_of_first_day():
    first = date(2026, 3, 1)
    bars, _ = ys.parse_kline(kline_result([bar(date(2026, 3, 1))]), "2330.TW", "1mo", first=first, last=TODAY)
    assert len(bars) == 1
    with pytest.raises(ys.SparkError, match="bar_out_of_range"):
        ys.parse_kline(kline_result([bar(date(2026, 2, 1))]), "2330.TW", "1mo", first=first, last=TODAY)


def test_sdk_log_summary_keeps_only_known_values(tmp_path):
    (tmp_path / "a.txt").write_text("\n".join([
        "2026/12/15 00:24:20.37 [Error      ] [Login] x",
        "[1]ExceptionType : [System.Security.Cryptography.CryptographicException]",
        "[1]Message : [帳號 S981r0256970 密碼錯誤 A123456789]",
        "2026/12/15 00:24:20.37 [Error      ] [S981r0256970] x",
        "2026/12/15 00:24:20.37 [Error      ] [王小明] x",
        "2026/12/15 00:24:20.37 [Error      ] [Abcdefgh] x",
        "[1]ExceptionType : [A123456789]",
        "[1]ExceptionType : [S981r0256970]",
        "[1]ExceptionType : [System.Abc1234567Exception]",
        "[1]ExceptionType : [System.AliceSmithException]",
        "[1]Message : [ExceptionType : [System.NullReferenceException]]",
        "note [Error ] [Open] not at line start",
        "2026/12/15 00:24:20.37 [Error      ] [開啟連線] x",
        "[2]ExceptionType : [System.NullReferenceException]",
        "2026/12/12 16:53:34.4188192 [Error      ] [GetAPIInfoForJson] [1]ExceptionType : [System.Net.Http.HttpRequestException]",
        "2026/12/12 16:53:34.4188192 [Error      ] [Login] [1]ExceptionType : [A123456789]",
    ]), encoding="utf-8")
    (tmp_path / "b.txt").write_bytes("2026/12/15 00:24:20.37 [Error ] [登入] x\n".encode("big5"))
    summary = ys.sdk_log_summary(str(tmp_path))
    assert summary == ["tag:Login", "type:System.Security.Cryptography.CryptographicException", "tag:開啟連線",
                       "type:System.NullReferenceException", "tag:GetAPIInfoForJson",
                       "type:System.Net.Http.HttpRequestException", "tag:登入"]
    assert ys.sdk_log_summary(str(tmp_path / "missing")) == []


def test_login_refusal_reports_callback_code_and_pfx_check(pfx):
    sdk = make_sdk()

    def refuse(self, *args):
        self.emit(0, 1, "", "duplicate connect")  # Must not be reported as the refusal.
        self.emit(1, 0, "Login", NS(LoginStatus=NS(MsgCode="0001")))  # A success code must not mask the refusal.
        self.emit(1, 99, "", "unknown")
        self.emit(1, 9, "", "憑證異常")
        return False

    def refuse_with_text(self, *args):
        self.emit(1, 100000, "", "Login 執行異常，取得憑證失敗")
        self.emit(1, 100000, "", "S00001234567 王小明 unknown text")
        self.emit(1, 100000, "Login", NS(LoginStatus=NS(MsgCode="-0003")))
        self.emit(1, 100000, "", "Login 執行異常，認證資料無法取得")  # After the reply: not read.
        return False

    sdk.YuantaSparkAPITrader = lambda log_dir: type("T", (FakeTrader,), {"Login": refuse})(sdk, log_dir)
    session = session_for(pfx, sdk)
    with pytest.raises(ys.SparkError) as caught:
        with session:
            pass
    assert caught.value.code == "login_rejected_certificate_error" and session.connected_once
    sdk = make_sdk()
    sdk.YuantaSparkAPITrader = lambda log_dir: type("T", (FakeTrader,), {"Login": refuse_with_text})(sdk, log_dir)
    session = session_for(pfx, sdk)
    with pytest.raises(ys.SparkError) as caught:
        with session:
            pass
    assert caught.value.code == "login_rejected_cert_read_failed_other_message_-0003_msg_other"
    assert "S0000" not in str(caught.value) and "王" not in str(caught.value)

    flooded = ys.SparkSession(ys.SparkSettings.from_env(env(pfx)), sdk=make_sdk(), list_type=Lists(), timeout=1)
    for _ in range(50):
        flooded._events.put((1, 100000, "", "unknown"))
    ticks = iter([0.0, 0.0, 10.0])
    with patch.object(ys._time, "monotonic", lambda: next(ticks, 10.0)):
        assert flooded._refusal_code() == "login_rejected_other_message"
    assert flooded._events.qsize() == 49  # Stopped at the deadline, not when the queue ran dry.
    settings = ys.SparkSettings.from_env(env(pfx))
    checked = ys.SparkSession(settings, sdk=make_sdk(), list_type=Lists(), timeout=1,
                              pfx_check=lambda path, password: "pfx_expired")
    with pytest.raises(ys.SparkError, match="pfx_expired"):
        with checked:
            pass


def test_probe_reports_connected_and_log_summary_on_failure(pfx):
    sdk = make_sdk(login_code="0102")

    def factory(settings, log_dir):
        with open(os.path.join(log_dir, "sdk.txt"), "w", encoding="utf-8") as handle:
            handle.write("2026/12/15 00:00:00.1 [Error ] [Login] x\n[1]ExceptionType : [System.InvalidOperationException]\n"
                         "[1]Message : [S00001234567]\n")
        return ys.SparkSession(settings, sdk=sdk, list_type=Lists(), timeout=1, log_dir=log_dir)

    result = spark_probe.probe(env(pfx), session_factory=factory)
    assert result["connected"] is True and result["error"] == "login_failed_0102"
    assert result["sdk_log"] == ["tag:Login", "type:System.InvalidOperationException"]
    assert ACCOUNT not in json.dumps(result)


def test_server_message_key_reports_numbers_only():
    assert ys.server_message_key("密碼錯誤，請重新輸入") == 104
    assert ys.server_message_key("王小明 S00001234567 密碼錯誤，請重新輸入 A123456789") == 104
    assert ys.server_message_key("密碼輸入錯誤(不能含有單引號)") == 143
    assert ys.server_message_key("王小明") is None and ys.server_message_key(None) is None
    assert ys.server_message_key("連線逾時，請重新登入") == 117
    phrases = [phrase for _, phrase in ys.SERVER_MESSAGES]
    assert len(set(phrases)) == len(phrases) and all(p == p.strip() and p for p in phrases)
    assert all(isinstance(key, int) for key, _ in ys.SERVER_MESSAGES)


def _rsa_pair(bits=3072):
    import base64
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    private = rsa.generate_private_key(public_exponent=65537, key_size=bits)
    der = private.public_key().public_bytes(serialization.Encoding.DER,
                                            serialization.PublicFormat.SubjectPublicKeyInfo)
    return private, base64.b64encode(der).decode()


def _unseal(private, sealed):
    import base64
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    blob = base64.b64decode(sealed)
    size = private.key_size // 8
    key = private.decrypt(blob[:size], padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),
                                                    algorithm=hashes.SHA256(), label=None))
    import zlib

    return json.loads(zlib.decompress(AESGCM(key).decrypt(blob[size:size + 12], blob[size + 12:], None)))


def test_probe_seals_refusal_texts_only_for_the_key_holder(pfx):
    secret_text = "王小明 S00001234567 帳號狀態異常"

    def refuse(self, *args):
        self.emit(1, 100000, "Login", NS(LoginStatus=NS(MsgCode="0003", MsgContent=secret_text)))
        return False

    def factory(settings, log_dir):
        sdk = make_sdk()
        sdk.YuantaSparkAPITrader = lambda d: type("T", (FakeTrader,), {"Login": refuse})(sdk, d)
        return ys.SparkSession(settings, sdk=sdk, list_type=Lists(), timeout=1, log_dir=log_dir)

    private, public = _rsa_pair()
    result = spark_probe.probe(dict(env(pfx), SPARK_DIAG_PUBKEY=public), session_factory=factory)
    assert result["error"] == "login_rejected_0003_msg_other"
    output = json.dumps(result, ensure_ascii=False)
    assert "王" not in output and ACCOUNT not in output and "異常" not in output
    assert _unseal(private, result["sealed"]) == {"texts": [secret_text], "logs": {}}
    plain = spark_probe.probe(env(pfx), session_factory=factory)
    assert "sealed" not in plain and "王" not in json.dumps(plain, ensure_ascii=False)
    _, weak = _rsa_pair(2048)
    for bad in (weak, "not base64!", ""):
        out = spark_probe.probe(dict(env(pfx), SPARK_DIAG_PUBKEY=bad), session_factory=factory)
        assert "sealed" not in out and "王" not in json.dumps(out, ensure_ascii=False)
        if bad:
            assert out["sealed_error"] == "diag_key_invalid"


def test_failed_login_reply_after_accept_is_sealed(pfx):
    def accept_then_refuse(self, *args):
        self.emit(1, 100000, "", "Login 執行異常，認證資料無法取得")
        self.emit(1, 0, "Login", NS(LoginStatus=NS(MsgCode="0003", MsgContent="帳號狀態異常 S00001234567")))
        return True

    def factory(settings, log_dir):
        sdk = make_sdk()
        sdk.YuantaSparkAPITrader = lambda d: type("T", (FakeTrader,), {"Login": accept_then_refuse})(sdk, d)
        return ys.SparkSession(settings, sdk=sdk, list_type=Lists(), timeout=1, log_dir=log_dir)

    private, public = _rsa_pair()
    result = spark_probe.probe(dict(env(pfx), SPARK_DIAG_PUBKEY=public), session_factory=factory)
    assert result["error"] == "login_failed_0003" and ACCOUNT not in json.dumps(result)
    assert _unseal(private, result["sealed"])["texts"] == ["Login 執行異常，認證資料無法取得", "帳號狀態異常 S00001234567"]


def test_successful_login_seals_nothing(pfx):
    def chatty(self, *args):
        self.emit(1, 100000, "", "Login 執行異常，認證資料無法取得")
        return FakeTrader.Login(self, *args)

    def factory(settings, log_dir):
        sdk = make_sdk()
        sdk.YuantaSparkAPITrader = lambda d: type("T", (FakeTrader,), {"Login": chatty})(sdk, d)
        return ys.SparkSession(settings, sdk=sdk, list_type=Lists(), timeout=1, log_dir=log_dir)

    _, public = _rsa_pair()
    result = spark_probe.probe(dict(env(pfx), SPARK_DIAG_PUBKEY=public), session_factory=factory)
    assert result["authenticated"] is True and "sealed" not in result


def test_probe_seals_sdk_logs_when_login_fails_silently(pfx):
    def silent(self, *args):
        with open(os.path.join(self.log_dir, "System.txt"), "w", encoding="big5") as handle:
            handle.write("[LoginPfx] Error:王小明 S00001234567 something broke\n")
        return False

    def factory(settings, log_dir):
        sdk = make_sdk()
        sdk.YuantaSparkAPITrader = lambda d: type("T", (FakeTrader,), {"Login": silent})(sdk, d)
        return ys.SparkSession(settings, sdk=sdk, list_type=Lists(), timeout=1, log_dir=log_dir)

    private, public = _rsa_pair()
    result = spark_probe.probe(dict(env(pfx), SPARK_DIAG_PUBKEY=public), session_factory=factory)
    assert result["error"] == "login_rejected"
    output = json.dumps(result, ensure_ascii=False)
    assert "王" not in output and ACCOUNT not in output and "broke" not in output
    opened = _unseal(private, result["sealed"])
    import base64

    assert opened["texts"] == []
    assert "something broke" in base64.b64decode(opened["logs"]["System.txt"]).decode("big5")


def test_log_tails_keep_newest_bytes_and_prefer_system_logs(tmp_path, monkeypatch):
    import base64

    monkeypatch.setattr(spark_probe, "LOG_TAIL_BYTES", 10)
    monkeypatch.setattr(spark_probe, "LOG_TOTAL_BYTES", 15)
    (tmp_path / "a_other.txt").write_bytes(b"0123456789abcdefOTHER")
    (tmp_path / "z_System.txt").write_bytes(b"old old old NEWEST-ERR")
    tails = spark_probe.log_tails(str(tmp_path))
    assert base64.b64decode(tails["z_System.txt"]) == b"NEWEST-ERR"[-10:]
    assert base64.b64decode(tails["a_other.txt"]) == b"OTHER"
    assert spark_probe.log_tails(str(tmp_path / "missing")) == {}


def test_login_waits_until_sdk_is_ready(pfx):
    sdk = make_sdk()
    states = iter([False, False, True])
    seen = []

    def ready(trader):
        value = next(states)
        seen.append(value)
        return value

    session = ys.SparkSession(ys.SparkSettings.from_env(env(pfx)), sdk=sdk, list_type=Lists(), timeout=1,
                              ready_check=ready)
    with session:
        assert session._state == "logged_in"
    assert seen == [False, False, True]

    never = ys.SparkSession(ys.SparkSettings.from_env(env(pfx)), sdk=make_sdk(), list_type=Lists(), timeout=0.2,
                            ready_check=lambda trader: False)
    with pytest.raises(ys.SparkError, match="sdk_not_ready"):
        with never:
            pass
    assert never.connected_once


def test_place_stock_order_needs_both_switches_and_validates(pfx, monkeypatch):
    from decimal import Decimal
    from app.providers import yuanta_spark_orders as so
    sdk = make_sdk()
    sdk.replies[ys.ORDER_METHOD] = lambda *a: NS(Success=True, objValue=NS(
        ResultCount=NS(MsgCode="0001", MsgContent="ok", Count=1),
        ResultList=[NS(ReplyCode=0, OrderNO="A0001", ErrNO="", ErrType="", Advisory="")]))
    request = so.OrderRequest(action="new", symbol="2330", side="buy", board="odd", shares=10,
                              price=Decimal("940"), request_id="0123456789abcdef0123")
    row = quote_row(Time=datetime(2026, 12, 11, 9, 59), HighPrice=1010, LowPrice=990)
    row.UpStopPrice, row.DownStopPrice = 1034.0, 846.0
    sdk.replies["GetWatchListAllSync"] = lambda *a: NS(Success=True, ErrorMessage="", objValue=NS(QueryWatchList=[row]))
    kwargs = dict(limits=so.OrderLimits(), usage=so.DayUsage(), instrument=so.Instrument("2330", "STOCK"),
                  trading_day=True, guard=lambda: True)
    settings = ys.SparkSettings.from_env(env(pfx))
    plain = ys.SparkSession(settings, sdk=sdk, list_type=Lists(), timeout=1, clock=lambda: NOW.replace(hour=10),
                            limiter=ys.RateLimiter({m: 0 for m in list(ys.QUERY_METHODS) + [ys.ORDER_METHOD]}))
    monkeypatch.setenv("YUANTA_SPARK_ALLOW_PROD_ORDERS", "true")
    with plain:
        with pytest.raises(PermissionError):  # Session not opened for orders.
            plain.place_stock_order(request, **kwargs)
    session = ys.SparkSession(settings, sdk=sdk, list_type=Lists(), timeout=1, clock=lambda: NOW.replace(hour=10), allow_orders=True,
                              limiter=ys.RateLimiter({m: 0 for m in list(ys.QUERY_METHODS) + [ys.ORDER_METHOD]}))
    with session:
        monkeypatch.setenv("YUANTA_SPARK_ALLOW_PROD_ORDERS", "true")
        try:  # No buy limits set in this process: no buy, whatever the caller passes.
            session.place_stock_order(request, **kwargs)
            raise AssertionError("a buy went out without limits")
        except so.OrderRejected as exc:
            assert exc.code == "limits_not_set"
        for name, value in (("SPARK_MAX_SHARES_PER_ORDER", "1000"), ("SPARK_MAX_NOTIONAL_PER_ORDER", "10000"),
                            ("SPARK_MAX_ORDERS_PER_DAY", "10"), ("SPARK_MAX_NOTIONAL_PER_DAY", "20000")):
            monkeypatch.setenv(name, value)
        monkeypatch.delenv("YUANTA_SPARK_ALLOW_PROD_ORDERS", raising=False)
        with pytest.raises(PermissionError):  # Environment switch off.
            session.place_stock_order(request, **kwargs)
        monkeypatch.setenv("YUANTA_SPARK_ALLOW_PROD_ORDERS", "true")
        with pytest.raises(PermissionError):  # Amendments are not offered.
            session.place_stock_order(so.OrderRequest(**{**request.__dict__, "action": "change_price"}), **kwargs)
        with pytest.raises(so.OrderRejected):  # Validated inside: outside the band.
            session.place_stock_order(so.OrderRequest(**{**request.__dict__, "price": Decimal("2000")}), **kwargs)
        outcome = session.place_stock_order(request, **kwargs)
        assert outcome == ys.OrderOutcome("accepted", "", "A0001")
        trader = sdk.traders[-1]
        name, args = [c for c in trader.calls if c[0] == ys.ORDER_METHOD][0]
        assert args[0] == ACCOUNT and args[2] == "UTF8"
        order = args[1][0]
        assert (order.APCode, order.TradeKind, order.OrderType, order.PriceFlag, order.OrderQty, order.Price,
                order.Time_in_force, order.BasketNo, order.BuySell, order.Identify) == \
            (4, 0, "0", " ", 10, 940.0, "0", "0123456789abcdef0123", "B", 1)
        sdk.replies[ys.ORDER_METHOD] = lambda *a: (_ for _ in ()).throw(RuntimeError("socket"))
        assert session.place_stock_order(request,
                                         **kwargs).state == "unknown"
        # The caller's last check runs after the limiter wait: False sends nothing.
        before = len([c for c in trader.calls if c[0] == ys.ORDER_METHOD])
        with pytest.raises(so.OrderHalted):
            session.place_stock_order(request, **{**kwargs, "guard": lambda: False})
        with pytest.raises(PermissionError):  # A new order without the caller's last check.
            session.place_stock_order(request, **{k: v for k, v in kwargs.items() if k != "guard"})
        assert len([c for c in trader.calls if c[0] == ys.ORDER_METHOD]) == before
        # Sell limits too: all four set here cap a sell whatever the caller passes; a partial set refuses it.
        sell = so.OrderRequest(**{**request.__dict__, "side": "sell", "request_id": "0123456789abcdef0124"})
        for name, value in (("SPARK_MAX_SELL_SHARES_PER_ORDER", "5"), ("SPARK_MAX_SELL_NOTIONAL_PER_ORDER", "100000"),
                            ("SPARK_MAX_SELL_ORDERS_PER_DAY", "5")):
            monkeypatch.setenv(name, value)
        for expected in ("sell_limits_incomplete", "over_shares_per_order"):
            try:
                session.place_stock_order(sell, **{**kwargs, "limits": so.POSITION_ONLY})
                raise AssertionError("sell went out over the limits")
            except so.OrderRejected as exc:
                assert exc.code == expected
            monkeypatch.setenv("SPARK_MAX_SELL_NOTIONAL_PER_DAY", "1000000")
        # Buy limits come from this process's environment, not from the caller.
        monkeypatch.setenv("SPARK_MAX_SHARES_PER_ORDER", "5")
        with pytest.raises(so.OrderRejected):
            session.place_stock_order(request, **{**kwargs, "limits": so.OrderLimits(max_shares_per_order=999_000)})
        monkeypatch.setenv("SPARK_MAX_SHARES_PER_ORDER", "1000")
        # Failures before the SDK order call are "not sent" (never unknown): no limits used, no report to wait for.
        sent = len([c for c in trader.calls if c[0] == ys.ORDER_METHOD])
        class NoOrderMethod:  # The SDK object lost its order method: fails before any call.
            def __getattr__(self, name):
                if name == ys.ORDER_METHOD:
                    raise AttributeError(name)
                return getattr(trader, name)
        session._trader = NoOrderMethod()
        with pytest.raises(so.OrderNotSent, match="prepare_failed"):
            session.place_stock_order(request, **kwargs)
        session._trader = trader
        assert len([c for c in trader.calls if c[0] == ys.ORDER_METHOD]) == sent
        def broken_guard():
            raise RuntimeError("database is locked")
        with pytest.raises(so.OrderNotSent, match="guard_failed"):  # The ledger read failed: nothing sent.
            session.place_stock_order(request, **{**kwargs, "guard": broken_guard})
        assert len([c for c in trader.calls if c[0] == ys.ORDER_METHOD]) == sent
        real_wait = session._limiter.wait
        session._limiter.wait = lambda method: (trader.emit(0, 2, "", "Disconnect")  # Drops while waiting to send.
                                                if method == ys.ORDER_METHOD else real_wait(method))
        with pytest.raises(so.OrderNotSent) as caught:
            session.place_stock_order(request, **kwargs)
        assert caught.value.code == "disconnected" and session.state == "closed"
        session._limiter.wait = real_wait
        with pytest.raises(so.OrderNotSent, match="quote_unavailable"):  # The quote read fails first now.
            session.place_stock_order(request, **kwargs)
        assert len([c for c in trader.calls if c[0] == ys.ORDER_METHOD]) == sent
