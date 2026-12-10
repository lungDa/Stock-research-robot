from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from app.day_trader.yuanta_readiness import YuantaReadiness
from app.services.freshness import TAIPEI
from app.services.watchlist_live_quotes import SparkWatchlistPort, WatchlistQuoteSession, spark_trade

OWNER = "U" + "a" * 32
READY = YuantaReadiness(application_approved=True, market_data_entitled=True,
                        sdk_verified=True, runtime_verified=True, credentials_configured=True)
AT = datetime(2026, 12, 4, 10, tzinfo=TAIPEI)
NEW = {"upper": "100", "lower": "90", "updated_at": (AT - timedelta(days=1)).isoformat()}


def trade(seconds, price, market="TWSE", code="2330", flag="IndexFlag29", volume=1):
    return NS(MarketType=market, StkCode=code, IndexFlag=flag, IndexFlag_29=NS(
        Deal=price, Vol=volume, Time=NS(bytHour=10, bytMin=0, bytSec=seconds, ushtMSec=0),
    ))


@pytest.fixture
def setup():
    sdk, close = Mock(), Mock()
    sdk.SubscribeWatchlistAll.return_value = sdk.UnSubscribeWatchlistAll.return_value = True
    port = SparkWatchlistPort(sdk, "masked", tuple, close)
    state = {"tracked": {"2330.TW", "6488.TWO", "2412.TW"}, "rules": {
        "2330.TW": NEW, "6488.TWO": NEW, "9999.TW": NEW,
    }, "eligible": True}
    def rules(owner):
        assert owner == OWNER
        return {s: rule for s, rule in state["rules"].items() if s in state["tracked"]}
    session = WatchlistQuoteSession(OWNER, READY, port, rules=rules,
                                   eligible=lambda u: state["eligible"],
                                   read=lambda *_: {AT.date().isoformat(): True})
    return session, sdk, close, state


def on(s, second, price, **kwargs):
    return s.on_spark(2, "SubscribeWatchlistAll", trade(second, price, **kwargs),
                      exchange_day=AT.date(), regular_trade=True, now=AT + timedelta(seconds=second))


def test_exact_scope_diff_and_no_duplicate_subscription(setup):
    s, sdk, _, state = setup
    s.refresh(AT)
    s.refresh(AT + timedelta(seconds=5))
    sdk.SubscribeWatchlistAll.assert_called_once_with("masked", (("TWSE", "2330"), ("TWOTC", "6488")))
    state["tracked"].remove("2330.TW")
    state["rules"]["2412.TW"] = NEW
    s.refresh(AT + timedelta(seconds=10))
    sdk.UnSubscribeWatchlistAll.assert_called_once_with("masked", (("TWSE", "2330"),))
    assert sdk.SubscribeWatchlistAll.call_args.args == ("masked", (("TWSE", "2412"),))
    assert s.symbols == {"2412.TW", "6488.TWO"}


def test_crossing_uses_only_current_scoped_regular_trades(setup):
    s, _, _, _ = setup
    s.refresh(AT)
    assert on(s, 1, 99) is None
    assert on(s, 2, 101, code="2412") is None
    assert on(s, 2, 101, market="TWSEODD") is None
    assert on(s, 2, 101, flag="IndexFlag28") is None
    assert on(s, 3, 101, volume=-2147483648) is None
    x = on(s, 4, 100, volume=-2147483647)
    assert (x.symbol, x.direction, x.price, x.threshold) == ("2330.TW", "upper", "100", "100")
    assert on(s, 4, 100) is None
    assert on(s, 5, 101) is None
    assert on(s, 6, 90).direction == "lower"


def test_removed_before_refresh_and_no_baseline_reuse(setup):
    s, _, _, state = setup
    s.refresh(AT)
    assert on(s, 1, 99) is None
    state["tracked"].remove("2330.TW")
    assert on(s, 2, 101) is None
    s.refresh(AT + timedelta(seconds=3))
    assert on(s, 4, 102) is None
    state["tracked"].add("2330.TW")
    s.refresh(AT + timedelta(seconds=5))
    assert on(s, 6, 102) is None


def test_unsuccessful_unsubscribe_closes_session(setup):
    s, sdk, close, state = setup
    s.refresh(AT)
    state["eligible"] = False
    sdk.UnSubscribeWatchlistAll.return_value = False
    with pytest.raises(RuntimeError, match="unsubscribe"):
        s.refresh(AT + timedelta(seconds=5))
    assert s.closed and not s.symbols
    close.assert_called_once_with()
    assert on(s, 6, 101) is None


def test_scope_expiry_and_market_close(setup):
    s, sdk, _, _ = setup
    s.refresh(AT)
    assert on(s, 13, 99) is None
    assert on(s, 16, 101) is None
    s.refresh(AT + timedelta(seconds=17))
    assert on(s, 18, 101) is None
    s.refresh(AT.replace(hour=14))
    assert not s.symbols and sdk.UnSubscribeWatchlistAll.call_count == 1


def test_gate_and_unverified_metadata(setup):
    _, _, _, _ = setup
    with pytest.raises(PermissionError):
        WatchlistQuoteSession(OWNER, YuantaReadiness(), Mock())
    with pytest.raises(ValueError):
        WatchlistQuoteSession("C" + "a" * 32, READY, Mock())
    for exchange_day, regular_trade in [(None, True), (AT, True), (AT.date(), False)]:
        assert spark_trade(2, "SubscribeWatchlistAll", trade(1, 99),
                           exchange_day=exchange_day, regular_trade=regular_trade) is None


def test_real_repository_watchlist_intersection(setup, monkeypatch):
    from app.services import price_alerts
    _, sdk, _, _ = setup
    port = SparkWatchlistPort(sdk, "masked", tuple, Mock())
    monkeypatch.setattr(price_alerts, "watches", lambda owner: ["2330.TW", "2412.TW"])
    monkeypatch.setattr(price_alerts, "get", lambda key, default: {"2330.TW": NEW, "6488.TWO": NEW})
    s = WatchlistQuoteSession(OWNER, READY, port, eligible=lambda _: True,
                             read=lambda *_: {AT.date().isoformat(): True})
    s.refresh(AT)
    assert s.symbols == {"2330.TW"}


def test_rule_update_resets_baseline_and_disabled_scope_stops(setup):
    s, sdk, _, state = setup
    s.refresh(AT)
    assert on(s, 1, 99) is None
    state["rules"]["2330.TW"] = {**NEW, "updated_at": (AT + timedelta(seconds=1)).isoformat()}
    assert on(s, 2, 101) is None
    s.refresh(AT + timedelta(seconds=3))
    assert on(s, 4, 102) is None
    state["eligible"] = False
    s.refresh(AT + timedelta(seconds=5))
    assert not s.symbols
    assert sdk.UnSubscribeWatchlistAll.call_count == 1


def test_missing_calendar_never_subscribes(setup):
    _, sdk, close, _ = setup
    s = WatchlistQuoteSession(OWNER, READY, SparkWatchlistPort(sdk, "masked", tuple, close),
                             rules=lambda _: {"2330.TW": NEW}, eligible=lambda _: True, read=lambda *_: {})
    s.refresh(AT)
    sdk.SubscribeWatchlistAll.assert_not_called()
