import random
from datetime import date, datetime, timedelta

import pytest

from app.day_trader.entry_timer import TimedBar
from app.day_trader.monte_carlo import SLOTS, history_orb, session_ratios, simulate, verdict
from app.services.freshness import TAIPEI

TRADE = date(2026, 12, 14)


def session(day, rng, drift=0.0, start=100.0):
    bars, price = [], start
    base = datetime(day.year, day.month, day.day, 9, 5, tzinfo=TAIPEI)
    for i in range(SLOTS):
        o = price
        c = max(1.0, o * (1 + rng.gauss(drift, 0.003)))
        h, l = max(o, c) * (1 + abs(rng.gauss(0, 0.001))), min(o, c) * (1 - abs(rng.gauss(0, 0.001)))
        bars.append(TimedBar(base + timedelta(minutes=5 * i), o, h, l, c, 1000))
        price = c
    return bars


def history(n=40, drift=0.0, seed=1, before=TRADE):
    rng = random.Random(seed)
    return {before - timedelta(days=i + 1): session(before - timedelta(days=i + 1), rng, drift) for i in range(n)}


def run(hist, **kw):
    args = dict(trade_date=TRADE, entry_end=datetime(2026, 12, 14, 9, 20, tzinfo=TAIPEI), entry=100, stop=99,
                target=101, shares=1000, simulations=2000, seed=7)
    return simulate(hist, **{**args, **kw})


def test_probabilities_sum_to_one_and_seed_repeats():
    r = run(history())
    assert r["status"] == "ok" and r["n_history_days"] == 40
    assert r["p_target_first"] + r["p_stop_first"] + r["p_neither"] == pytest.approx(1)
    assert run(history()) == r
    assert run(history(), seed=8) != r
    assert r["price_at_flat_percentiles"]["5"] <= r["price_at_flat_percentiles"]["50"] <= r["price_at_flat_percentiles"]["95"]
    assert "樣本" in verdict(r)


def test_drift_moves_the_odds_and_net_r_counts_costs():
    up, down = run(history(drift=0.002)), run(history(drift=-0.002))
    assert up["p_target_first"] > up["p_stop_first"] and down["p_stop_first"] > down["p_target_first"]
    assert up["mean_net_r"] > down["mean_net_r"]
    flat = run(history(drift=0.0, seed=3), block=1)
    assert flat["mean_net_r"] < 0.1  # costs make a symmetric coin flip slightly negative


def test_no_look_ahead_and_minimum_history():
    future = history(n=40, before=TRADE + timedelta(days=60))  # all on/after the trade date except a few
    eligible = sum(1 for d in future if d < TRADE)
    r = run(future)
    assert r["status"] == "insufficient_history" or r["n_history_days"] == eligible
    assert run(history(n=10))["status"] == "insufficient_history"


def test_gap_through_stop_fills_at_open():
    rng = random.Random(2)
    hist = {}
    for i in range(25):
        day = TRADE - timedelta(days=i + 1)
        bars = session(day, rng)
        # slot 4 (ends 09:25) gaps 5% down on open in every past session
        b = bars[4]
        prev = bars[3].close
        bars[4] = TimedBar(b.end, prev * 0.95, prev * 0.95, prev * 0.94, prev * 0.945, 1000)
        hist[day] = bars
    r = run(hist, stop=99, target=110)
    assert r["p_stop_first"] == 1 and r["gap_fills"] == 2000
    assert r["net_r_p05"] < -1  # a gap loses more than 1R


def test_session_ratios_need_complete_sessions():
    with pytest.raises(ValueError):
        session_ratios(session(TRADE, random.Random(1))[:-1])


def test_history_orb_counts_fired_sessions():
    r = history_orb(history(drift=0.001), trade_date=TRADE)
    assert r["sessions"] == 40 and r["fired"] == r["target_first"] + r["stop_first"] + r["neither"]


def test_mislabelled_future_session_is_dropped_and_utc_entry_works():
    hist = history(n=25)
    rng = random.Random(9)
    future = TRADE + timedelta(days=5)
    hist[TRADE - timedelta(days=100)] = session(future, rng)  # future bars under a past key
    r = run(hist)
    assert r["n_history_days"] == 25
    from datetime import timezone
    utc_entry = datetime(2026, 12, 14, 1, 20, tzinfo=timezone.utc)  # 09:20 Taipei
    assert run(hist, entry_end=utc_entry)["status"] == "ok"


def test_earnings_turn_to_loss():
    from app.services.earnings_change import _growth
    assert _growth(-1, 2) == "轉虧" and _growth(1, -2) == "轉盈" and _growth(1, 0) is None
