from datetime import date
from decimal import Decimal

import pytest

from app.trading import order_intents as oi

DAY = date(2026, 12, 15)
REF = oi.Reference("2330", "STOCK", Decimal("950"), DAY)
CAP = Decimal("3000000")


def form(**kw):
    base = {"symbol": "2330", "buy_price": "940", "sell_price": "990", "quantity_mode": "shares", "quantity": "1000"}
    base.update(kw)
    return base


def rejected(code, f, ref=REF, cap=CAP):
    with pytest.raises(oi.IntentRejected) as caught:
        oi.build(f, ref, max_notional=cap)
    assert caught.value.code == code


def test_band_on_tick_grid():
    assert oi.price_band(REF) == (Decimal("855"), Decimal("1045"))
    assert oi.price_band(oi.Reference("0050", "ETF", Decimal("45.33"), DAY)) == (Decimal("40.80"), Decimal("49.86"))


@pytest.mark.parametrize("shares,legs", [
    (999, [{"board": "odd", "shares": 999}]),
    (1000, [{"board": "regular", "shares": 1000}]),
    (1001, [{"board": "regular", "shares": 1000}, {"board": "odd", "shares": 1}]),
    (2350, [{"board": "regular", "shares": 2000}, {"board": "odd", "shares": 350}]),
])
def test_legs(shares, legs):
    assert oi.legs(shares) == legs
    intent = oi.build(form(quantity=str(shares)), REF, max_notional=CAP)
    assert intent["legs"] == legs and sum(l["shares"] for l in intent["legs"]) == shares


def test_amount_mode_rounds_down():
    intent = oi.build(form(quantity_mode="amount", quantity="100000"), REF, max_notional=CAP)
    assert intent["shares"] == 106 and intent["notional"] == "99640.00"
    rejected("quantity_too_small", form(quantity_mode="amount", quantity="500"))


@pytest.mark.parametrize("kw,code", [
    (dict(symbol="2330.TW"), "invalid_symbol"),
    (dict(symbol="2317"), "invalid_symbol"),
    (dict(buy_price="990", sell_price="940"), "sell_must_exceed_buy"),
    (dict(buy_price="940", sell_price="940"), "sell_must_exceed_buy"),
    (dict(buy_price="940.5"), "off_tick_grid"),
    (dict(sell_price="990.5"), "off_tick_grid"),
    (dict(buy_price="1050", sell_price="1100"), "buy_above_band"),
    (dict(buy_price="abc"), "invalid_price"),
    (dict(buy_price="NaN"), "invalid_price"),
    (dict(buy_price="-1"), "invalid_price"),
    (dict(quantity="0"), "quantity_too_small"),
    (dict(quantity="1.5"), "invalid_quantity"),
    (dict(quantity="-5"), "invalid_quantity"),
    (dict(quantity="99999999"), "invalid_quantity"),
    (dict(quantity_mode="lots"), "invalid_quantity_mode"),
    (dict(quantity_mode="amount", quantity="abc"), "invalid_amount"),
])
def test_rejections(kw, code):
    rejected(code, form(**kw))


def test_caps_and_fingerprint():
    rejected("over_notional_per_order", form(quantity="4000"))
    a = oi.build(form(), REF, max_notional=CAP)
    b = oi.build(form(), REF, max_notional=CAP)
    c = oi.build(form(quantity="2000"), REF, max_notional=CAP)
    assert oi.fingerprint(a) == oi.fingerprint(b) != oi.fingerprint(c)
    rejected("unsupported_instrument", form(), ref=oi.Reference("2330", "WARRANT", Decimal("950"), DAY))
    rejected("invalid_form", None)


def test_gain_pct_or_condition():
    intent = oi.build(form(sell_gain_pct="3"), REF, max_notional=CAP)
    assert intent["sell_gain_pct"] == "3.00"
    assert intent["sell_rule"] == "after_fill_last_price_at_or_above_sell_or_gain"
    assert intent["gain_target_at_buy"] == "969.00"  # 940 * 1.03 = 968.2, up to the 1-point tick.
    plain = oi.build(form(), REF, max_notional=CAP)
    assert plain["sell_gain_pct"] is None and plain["sell_rule"] == "after_fill_last_price_at_or_above_sell"
    assert oi.fingerprint(intent) != oi.fingerprint(plain)
    assert oi.build(form(sell_gain_pct=""), REF, max_notional=CAP) == plain


@pytest.mark.parametrize("empty", ["", "  ", None])
def test_gain_only(empty):
    ref = oi.Reference("8926", "STOCK", Decimal("58.90"), date(2026, 12, 30))
    base = dict(symbol="8926", buy_price="55", sell_price=empty, sell_gain_pct="20", quantity="10")
    intent = oi.build(form(**base), ref, max_notional=Decimal("10000"))
    assert intent["sell_price"] is None and intent["sell_gain_pct"] == "20.00"
    assert intent["gain_target_at_buy"] == "66.00"
    assert intent["sell_rule"] == "after_fill_last_price_at_or_above_gain"
    assert intent["buy_waits"] is False
    # Below limit-down (53.10) the order is accepted and marked as waiting.
    waiting = oi.build(form(**{**base, "buy_price": "50"}), ref, max_notional=Decimal("10000"))
    assert waiting["buy_waits"] is True and waiting["band"][0] == "53.10" and waiting["gain_target_at_buy"] == "60.00"
    rejected("sell_target_missing", form(**{**base, "sell_gain_pct": ""}), ref=ref)
    rejected("invalid_price", form(**{**base, "sell_price": "abc"}), ref=ref)


def test_gain_only_target_must_fit_the_cap():
    f = form(sell_price="", sell_gain_pct="3")  # Buy 940,000; sell 969 * 1000 = 969,000.
    assert oi.build(f, REF, max_notional=Decimal("969000"))["shares"] == 1000
    rejected("over_notional_per_order", f, cap=Decimal("968999"))


@pytest.mark.parametrize("value", ["0", "20.01", "abc", "-3", "1e1", "３", "5.123"])
def test_gain_pct_rejected(value):
    rejected("invalid_gain_pct", form(sell_gain_pct=value))
