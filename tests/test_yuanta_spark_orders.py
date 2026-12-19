from datetime import date, datetime
from decimal import Decimal

import pytest

from app.providers import yuanta_spark_orders as so
from app.services.freshness import TAIPEI

NOW = datetime(2026, 12, 15, 10, 0, tzinfo=TAIPEI)  # Tuesday
TODAY = date(2026, 12, 15)
BAND = so.PriceBand(symbol="2330", day=TODAY, down=Decimal("855"), up=Decimal("1045"))
STOCK = so.Instrument("2330", "STOCK")
ACCOUNT = "S00001234567"
RID = "0123456789abcdef0123"


def request(**kw):
    base = dict(action="new", symbol="2330", side="buy", board="regular", shares=1000,
                price=Decimal("950"), request_id=RID)
    base.update(kw)
    return so.OrderRequest(**base)


def original(**kw):
    base = dict(order_no="A1234", trade_date=TODAY, account=ACCOUNT, symbol="2330", side="buy", board="regular",
                remaining_shares=2000, price=Decimal("950"))
    base.update(kw)
    return so.OriginalOrder(**base)


def check(req, *, limits=None, usage=None, now=NOW, band=BAND, instrument=STOCK, trading_day=True, orig=None,
          **kw):
    return so.validate(req, limits=limits or so.OrderLimits(max_shares_per_order=2000,
                                                            max_notional_per_order=Decimal("2000000"),
                                                            max_notional_per_day=Decimal("3000000")),
                       band=band, usage=usage or so.DayUsage(), now=now, account=ACCOUNT, instrument=instrument,
                       trading_day=trading_day, original=orig, **kw)


def rejected(code, req, **kw):
    with pytest.raises(so.OrderRejected) as caught:
        check(req, **kw)
    assert caught.value.code == code


def test_new_regular_order_fields():
    fields, notional = check(request())
    assert fields == {"Account": ACCOUNT, "APCode": 0, "TradeKind": 0, "OrderType": "0", "StkCode": "2330",
                      "BuySell": "B", "PriceFlag": " ", "Price": 950.0, "OrderQty": 1, "Time_in_force": "0",
                      "BasketNo": RID, "OrderNo": "", "TradeDate": "2026/12/15"}
    assert notional == Decimal("950000")


def test_odd_lot_uses_shares():
    fields, notional = check(request(board="odd", shares=10, price=Decimal("950")))
    assert fields["APCode"] == 4 and fields["OrderQty"] == 10 and notional == Decimal("9500")


@pytest.mark.parametrize("kw,code", [
    (dict(action="market"), "invalid_action"),
    (dict(side="short"), "invalid_side"),
    (dict(board="after_hours"), "invalid_board"),
    (dict(symbol="2330.TW"), "invalid_symbol"),
    (dict(request_id="x"), "invalid_request_id"),
    (dict(shares=500), "regular_board_needs_whole_lots"),
    (dict(board="odd", shares=1000), "odd_lot_must_be_under_1000"),
    (dict(shares=0), "invalid_quantity"),
    (dict(shares=1000.0), "invalid_quantity"),
    (dict(price=None), "limit_price_required"),
    (dict(price=Decimal("950.123")), "invalid_price"),
    (dict(price=Decimal("NaN")), "invalid_price"),
    (dict(price=Decimal("-1")), "invalid_price"),
    (dict(price=Decimal("1050")), "outside_price_band"),
    (dict(price=Decimal("950.5")), "off_tick_grid"),
])
def test_new_order_rejections(kw, code):
    rejected(code, request(**kw))


def test_limits_per_order_and_per_day():
    tight = so.OrderLimits()
    rejected("over_notional_per_order", request(), limits=tight)
    rejected("over_shares_per_order", request(shares=2000, price=Decimal("1")), limits=tight,
             band=so.PriceBand("2330", TODAY, Decimal("1"), Decimal("1045")))
    ok = so.OrderLimits(max_notional_per_order=Decimal("1000000"), max_notional_per_day=Decimal("1000000"),
                        max_orders_per_day=2)
    check(request(), limits=ok, usage=so.DayUsage(orders=1, notional=Decimal("50000")))
    rejected("over_orders_per_day", request(), limits=ok, usage=so.DayUsage(orders=2))
    rejected("over_notional_per_day", request(), limits=ok, usage=so.DayUsage(orders=0, notional=Decimal("50001")))


def test_trading_window_and_weekend():
    rejected("outside_trading_window", request(), now=datetime(2026, 12, 15, 8, 59, tzinfo=TAIPEI))
    rejected("outside_trading_window", request(), now=datetime(2026, 12, 15, 13, 25, tzinfo=TAIPEI))
    rejected("outside_trading_window", request(), now=datetime(2026, 12, 19, 10, 0, tzinfo=TAIPEI))


def amend(action, **kw):
    base = dict(action=action, shares=0, price=None, order_no="A1234", trade_date=TODAY)
    base.update(kw)
    return request(**base)


def test_cancel_change_qty_change_price():
    fields, added = check(amend("cancel"), orig=original())
    assert (fields["TradeKind"], fields["OrderNo"], fields["OrderQty"], fields["Price"], added) == (4, "A1234", 0, 0.0, 0)
    fields, _ = check(amend("change_qty", shares=1000), orig=original())
    assert (fields["TradeKind"], fields["OrderQty"]) == (3, 1)
    fields, added = check(amend("change_price", price=Decimal("940")), orig=original())
    assert (fields["TradeKind"], fields["Price"], added) == (7, 940.0, 0)
    fields, added = check(amend("change_price", price=Decimal("960")), orig=original())
    assert added == Decimal("20000")


@pytest.mark.parametrize("req,orig,code", [
    (amend("cancel", order_no="A12"), original(), "invalid_order_no"),
    (amend("cancel", trade_date=date(2026, 12, 14)), original(), "not_todays_order"),
    (amend("cancel"), None, "original_order_required"),
    (amend("cancel"), original(symbol="2317"), "original_order_mismatch"),
    (amend("cancel"), original(side="sell"), "original_order_mismatch"),
    (amend("cancel"), original(account="S00009999999"), "original_order_mismatch"),
    (amend("cancel"), original(order_no="B9999"), "original_order_mismatch"),
    (amend("cancel"), original(remaining_shares=0), "nothing_left_to_change"),
    (amend("cancel", shares=1000), original(), "unexpected_quantity"),
    (amend("cancel", price=Decimal("950")), original(), "unexpected_price"),
    (amend("change_qty", shares=3000), original(), "over_shares_per_order"),
    (amend("change_qty", shares=2000), original(remaining_shares=1000), "change_exceeds_remaining"),
    (amend("change_price", board="odd", price=Decimal("950")), original(board="odd", remaining_shares=10),
     "odd_lot_price_change_not_allowed"),
])
def test_amendment_rejections(req, orig, code):
    rejected(code, req, orig=orig)


def test_price_change_respects_caps():
    limits = so.OrderLimits(max_shares_per_order=2000, max_notional_per_order=Decimal("1900000"),
                            max_notional_per_day=Decimal("1950000"))
    rejected("over_notional_per_order", amend("change_price", price=Decimal("960")), orig=original(), limits=limits)
    limits = so.OrderLimits(max_shares_per_order=2000, max_notional_per_order=Decimal("2000000"),
                            max_notional_per_day=Decimal("1915000"))
    rejected("over_notional_per_day", amend("change_price", price=Decimal("960")), orig=original(), limits=limits,
             usage=so.DayUsage(orders=1, notional=Decimal("1900000")))


def test_reductions_allowed_over_daily_cap_and_reprice_respects_share_cap():
    full = so.DayUsage(orders=5, notional=Decimal("9999999"))
    check(amend("cancel"), orig=original(), usage=full)
    check(amend("change_qty", shares=1000), orig=original(), usage=full)
    check(amend("change_price", price=Decimal("940")), orig=original(), usage=full)
    small = so.OrderLimits(max_shares_per_order=1000, max_notional_per_order=Decimal("9999999"),
                           max_notional_per_day=Decimal("9999999"))
    rejected("over_shares_per_order", amend("change_price", price=Decimal("940")), orig=original(), limits=small)


def test_new_order_cannot_carry_order_identity():
    rejected("new_order_with_order_id", request(order_no="A1234"))
    rejected("new_order_with_order_id", request(trade_date=TODAY))
    rejected("new_order_with_order_id", request(), orig=original())


def test_trusted_context_is_required():
    rejected("unsupported_instrument", request(), instrument=None)
    rejected("unsupported_instrument", request(), instrument=so.Instrument("2330", "WARRANT"))
    rejected("unsupported_instrument", request(), instrument=so.Instrument("2317", "STOCK"))
    rejected("stale_price_band", request(), band=so.PriceBand("2317", TODAY, Decimal("1"), Decimal("2000")))
    rejected("stale_price_band", request(), band=so.PriceBand("2330", date(2026, 12, 14), Decimal("1"), Decimal("2000")))
    rejected("outside_trading_window", request(), trading_day=False)
    rejected("naive_time", request(), now=datetime(2026, 12, 15, 10, 0))
    rejected("invalid_usage", request(), usage=so.DayUsage(orders=-1))
    rejected("invalid_usage", request(), usage=so.DayUsage(notional=Decimal("-1")))
    rejected("invalid_usage", request(), usage=so.DayUsage(notional=Decimal("NaN")))


def test_production_needs_confirmed_contracts():
    rejected("unconfirmed_contract", request(), production=True)
    check(request(), production=True, confirmed={"regular_qty_unit_lots"})
    # Odd lots and cancels depend on no unconfirmed point; a quantity change needs both.
    check(request(board="odd", shares=10), production=True)
    change = request(action="change_qty", shares=1000, price=None, order_no="A1234", trade_date=TODAY)
    rejected("unconfirmed_contract", change, production=True, confirmed={"regular_qty_unit_lots"}, orig=original())
    check(change, production=True, confirmed=set(so.UNCONFIRMED), orig=original())


def test_confirmation_text_and_ids():
    assert so.confirmation_text(request()) == "NEW BUY 2330 REGULAR 1000SH @950.00"
    assert so.confirmation_text(amend("cancel")) == \
        "CANCEL BUY 2330 REGULAR #A1234"
    assert so.REQUEST_ID.fullmatch(so.new_request_id())


def test_limits_from_env():
    limits = so.OrderLimits.from_env({"SPARK_MAX_SHARES_PER_ORDER": "2000", "SPARK_MAX_NOTIONAL_PER_DAY": "300000"})
    assert limits.max_shares_per_order == 2000 and limits.max_notional_per_day == Decimal("300000")
    assert so.OrderLimits.from_env({}) == so.OrderLimits()
    for bad in ("0", "-5", "abc", "NaN"):
        with pytest.raises(so.OrderRejected, match="invalid_limit"):
            so.OrderLimits.from_env({"SPARK_MAX_NOTIONAL_PER_ORDER": bad})


def test_etf_tick_grid():
    band = so.PriceBand("0050", TODAY, Decimal("40"), Decimal("60"))
    etf = so.Instrument("0050", "ETF")
    check(request(symbol="0050", price=Decimal("45.01")), band=band, instrument=etf)
    rejected("off_tick_grid", request(symbol="0050", price=Decimal("55.01")), band=band, instrument=etf)


def test_required_limits_have_no_defaults():
    full = {"SPARK_MAX_SHARES_PER_ORDER": "1000", "SPARK_MAX_NOTIONAL_PER_ORDER": "10000",
            "SPARK_MAX_ORDERS_PER_DAY": "10", "SPARK_MAX_NOTIONAL_PER_DAY": "20000"}
    limits = so.OrderLimits.required_from_env(full)
    assert limits == so.OrderLimits(1000, Decimal("10000"), 10, Decimal("20000"))
    for name in full:
        for blank in ("", "  "):
            with pytest.raises(so.OrderRejected) as exc:
                so.OrderLimits.required_from_env({**full, name: blank})
            assert exc.value.code == "limits_not_set"
        for bad in ("0", "-1", "abc", "NaN", "Infinity", "1.5" if "SHARES" in name or "ORDERS" in name else "x"):
            with pytest.raises(so.OrderRejected) as exc:
                so.OrderLimits.required_from_env({**full, name: bad})
            assert exc.value.code == "invalid_limit"


def test_sell_limits_are_all_or_none():
    assert so.sell_limits_from_env({}) == ("position_only", so.POSITION_ONLY)
    full = {"SPARK_MAX_SELL_SHARES_PER_ORDER": "999", "SPARK_MAX_SELL_NOTIONAL_PER_ORDER": "50000",
            "SPARK_MAX_SELL_ORDERS_PER_DAY": "4", "SPARK_MAX_SELL_NOTIONAL_PER_DAY": "100000"}
    assert so.sell_limits_from_env(full) == ("explicit", so.OrderLimits(999, Decimal("50000"), 4, Decimal("100000")))
    with pytest.raises(so.OrderRejected) as exc:
        so.sell_limits_from_env({**full, "SPARK_MAX_SELL_ORDERS_PER_DAY": ""})
    assert exc.value.code == "sell_limits_incomplete"
    with pytest.raises(so.OrderRejected) as exc:
        so.sell_limits_from_env({**full, "SPARK_MAX_SELL_NOTIONAL_PER_DAY": "0"})
    assert exc.value.code == "invalid_limit"
