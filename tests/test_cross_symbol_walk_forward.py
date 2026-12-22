from datetime import date, datetime, time, timedelta
from decimal import Decimal
import hashlib
import json

import pytest

from app.day_trader import cross_symbol_walk_forward as cross
from app.services.freshness import TAIPEI
from scripts import check_cross_symbol_walk_forward as cli
from tests.test_holding_periods import sample

A, B, C = "2002.TW", "2303.TW", "2330.TW"
BASELINE, ALT = "fixed_60m", "next_bar"


def _dates(n):
    return [date(2024, 4, 1) + timedelta(days=i) for i in range(n)]


def _row(day, pnl, price=100, minute=0):
    stamp = datetime.combine(day, time(10, minute), TAIPEI)
    return {
        "signal_end": stamp.isoformat(),
        "exit_end": (stamp + timedelta(minutes=5)).isoformat(),
        "tick_costs_by_slippage_bps": {
            str(bps): {"status": "modeled", "net_twd": str(pnl), "buy_price": str(price)}
            for bps in (0, 5, 10)
        },
    }


def _mock_engine(monkeypatch):
    def daily(symbol, day, values):
        rows = {BASELINE: [], ALT: []}
        for i, (baseline, alternative, price) in enumerate(values):
            rows[BASELINE].append(_row(day, baseline, price, i))
            rows[ALT].append(_row(day, alternative, price, i))
        return {"matched_signals": len(values)}, rows
    monkeypatch.setattr(cross, "_daily_strategies", daily)


def test_no_lookahead_by_date_or_held_out_stock_and_common_day_only(monkeypatch):
    _mock_engine(monkeypatch)
    d0, d1, d2, d3, extra = _dates(5)
    sessions = {
        A: {d0: [(0, 4000, 100)], d1: [(0, 5000, 100)], d2: [(10, -5, 100)],
            d3: [(20, -6, 100)], extra: [(0, 50000, 100)]},
        B: {d0: [(10, -20, 100)], d1: [(20, -20, 100)], d2: [(0, 900, 100)], d3: [(0, 700, 100)]},
        C: {d0: [(10, -50, 100)], d1: [(10, -50, 100)], d2: [(0, 300, 100)], d3: [(0, 400, 100)]},
    }
    settings = {"train_sessions": 2, "test_sessions": 1, "min_train_trades": 2}
    r = cross.cross_symbol_walk_forward(sessions, **settings)
    first, second = r["folds"]
    target = first["held_out_results"][A]
    assert first["train_dates_taipei"] == [d0.isoformat(), d1.isoformat()]
    assert first["test_dates_taipei"] == [d2.isoformat()]
    assert second["test_dates_taipei"] == [d3.isoformat()]
    assert target["selected_strategy"] == BASELINE
    assert target["train_trades_by_symbol"] == {B: 2, C: 2}
    assert r["coverage_by_symbol"][A]["excluded_noncommon_dates_taipei"] == [extra.isoformat()]

    changes = {**sessions, A: {**sessions[A], d0: [(0, -20000, 100)],
                              d1: [(0, -20000, 100)], d2: [(0, 20000, 100)]},
               B: {**sessions[B], d3: [(50000, -50000, 100)]},
               C: {**sessions[C], d2: [(50000, -50000, 100)]}}
    changed = cross.cross_symbol_walk_forward(changes, **settings)
    after = changed["folds"][0]["held_out_results"][A]
    assert after["selected_strategy"] == target["selected_strategy"]
    assert after["peer_training_score_bps"] == target["peer_training_score_bps"]
    assert after["comparison"] != target["comparison"]
    assert not changed["tradable"]


def test_ranking_normalizes_to_notional_and_equal_weights_stocks(monkeypatch):
    _mock_engine(monkeypatch)
    train_day, test_day = _dates(2)
    r = cross.cross_symbol_walk_forward({
        A: {train_day: [(0, 1000, 1000)] * 10, test_day: []},
        B: {train_day: [(0, -20, 10)], test_day: []},
        C: {train_day: [], test_day: [(0, 1000, 100)]},
    }, train_sessions=1, test_sessions=1, min_train_trades=1)
    target = r["folds"][0]["held_out_results"][C]
    assert target["selected_strategy"] == BASELINE  # Alternative +10 and -20 bps, equally weighted.
    assert Decimal(target["peer_training_score_bps"]) == 0
    assert r["folds"][0]["held_out_results"][A]["status"] == "insufficient_peer_training_trades"


def test_tie_prefers_baseline_and_no_trades_stays_unknown(monkeypatch):
    _mock_engine(monkeypatch)
    dates = _dates(5)
    r = cross.cross_symbol_walk_forward(
        {s: {d: ([(0, 0, 100)] if d == dates[0] else []) for d in dates} for s in (A, B)},
        train_sessions=1, test_sessions=3, min_train_trades=1,
    )
    first, = r["folds"]
    assert first["held_out_results"][A]["selected_strategy"] == BASELINE
    assert first["held_out_results"][A]["status"] == "no_matched_test_trades"
    assert first["held_out_results"][A]["comparison"]["net_delta_twd_by_slippage_bps"]["10"] is None
    assert r["unused_trailing_dates_taipei"] == [dates[-1].isoformat()]
    assert not cross.cross_symbol_walk_forward({A: {dates[0]: []}, B: {dates[1]: []}})["folds"]


def test_real_engines_report_identical_test_cohort_for_model_and_baseline():
    bars = sample()
    first = bars[0].timestamp.date()
    second = first + timedelta(days=1)
    later = [type(b)(b.timestamp + timedelta(days=1), b.open, b.high, b.low, b.close, b.volume) for b in bars]
    r = cross.cross_symbol_walk_forward({s: {first: bars, second: later} for s in (B, C)},
                                        train_sessions=1, test_sessions=1, min_train_trades=1)
    for result in r["folds"][0]["held_out_results"].values():
        assert result["status"] == "evaluated"
        assert result["test_matched_trades"] == 1
        comparison = result["comparison"]
        for bps in ("0", "5", "10"):
            assert comparison["selected"][bps]["trades"] == comparison["baseline"][bps]["trades"] == 1


def test_cli_validates_reference_files_and_reports_coverage(tmp_path, monkeypatch):
    days = _dates(3)
    for symbol in ("2303", "2330"):
        rows = ["Datetime,Open,High,Low,Close,Volume"]
        for day in days[:2] if symbol == "2303" else days:
            start = datetime.combine(day, time(9), TAIPEI)
            for i in range(53):
                values = "100,103,99,102,200" if i == 21 else "100,101,99,100,100"
                rows.append(f"{start + timedelta(minutes=5*i)},{values}")
        archive = tmp_path / f"{symbol}.csv"
        archive.write_text("\n".join(rows) + "\n")
        monkeypatch.setitem(cli.ARCHIVE_SHA256, symbol, hashlib.sha256(archive.read_bytes()).hexdigest())
        (tmp_path / f"{symbol}-2024-04.json").write_text(json.dumps({
            "stat": "OK", "title": f"113年04月 {symbol} 測試", "date": "20240401",
            "fields": ["日期", "開盤價", "最低價", "最高價"],
            "data": [[f"113/04/{d.day:02d}", "100", "99", "103"] for d in days],
        }))
    r = cli.evaluate(tmp_path, ["2330", "2303"], ["2024-04"], train_sessions=1,
                     test_sessions=1, min_train_trades=1)
    assert r["common_dates_taipei"] == [d.isoformat() for d in days[:2]]
    assert list(r["reference_by_symbol"][B]["rejected_sessions"]) == [days[-1].isoformat()]
    assert r["coverage_by_symbol"][C]["excluded_noncommon_dates_taipei"] == [days[-1].isoformat()]
    with pytest.raises(ValueError, match="distinct"):
        cli.evaluate(tmp_path, ["2330", "2330"], ["2024-04"])
    (tmp_path / "2303-2024-04.json").write_text("<html>not official daily JSON</html>")
    with pytest.raises(ValueError, match="expected JSON"):
        cli.evaluate(tmp_path, ["2330", "2303"], ["2024-04"])


def test_validates_stock_scope_and_windows():
    with pytest.raises(ValueError, match="at least two"):
        cross.cross_symbol_walk_forward({A: {}})
    with pytest.raises(ValueError, match="canonical"):
        cross.cross_symbol_walk_forward({A: {}, "AAPL": {}})
    with pytest.raises(ValueError, match="positive"):
        cross.cross_symbol_walk_forward({A: {}, B: {}}, train_sessions=0)


def test_volume_stress_preserves_common_comparison_and_rejects_thin_future_window():
    from dataclasses import replace
    bars = sample()
    d0 = bars[0].timestamp.date()
    d1 = d0 + timedelta(days=1)
    liquid = [replace(bar, volume=bar.volume * 1000) for bar in bars]
    later = [replace(bar, timestamp=bar.timestamp + timedelta(days=1)) for bar in liquid]
    thin_later = [*later[:-1], replace(later[-1], volume=99999)]
    sessions = {A: {d0: liquid, d1: later}, B: {d0: liquid, d1: thin_later}}
    config = {"train_sessions": 1, "test_sessions": 1, "min_train_trades": 1}
    baseline = cross.cross_symbol_walk_forward(sessions, **config)
    stressed = cross.cross_symbol_walk_forward(sessions, max_participation_bps=100, **config)
    assert baseline["folds"][0]["held_out_results"][B]["test_matched_trades"] == 1
    assert stressed["common_dates_taipei"] == baseline["common_dates_taipei"]
    assert stressed["volume_stress"] == {
        "max_participation_bps": 100, "minimum_reported_volume_per_bar": 100000,
        "excluded_matched_signals_by_symbol": {A: 0, B: 1},
    }
    target = stressed["folds"][0]["held_out_results"]
    assert target[B]["status"] == "no_matched_test_trades"
    assert target[A]["status"] == "evaluated"
    for key in ("0", "5", "10"):
        assert target[A]["comparison"]["baseline"][key]["trades"] == 1
        assert target[A]["comparison"]["selected"][key]["trades"] == 1
        assert target[B]["comparison"]["selected"][key]["trades"] == 0


@pytest.mark.parametrize("bad", [True, 0, -1, 10001, 10.0])
def test_participation_requires_bounded_integer_bps(bad):
    with pytest.raises(ValueError, match="1 to 10000"):
        cross.minimum_bar_volume(bad)


def test_participation_rounds_required_volume_up():
    assert cross.minimum_bar_volume(3333) == 3001


# --- v2 (peer_rule="pooled", pre-registered 2026-12-21) ---------------------

def _peer_counts_case(monkeypatch, counts_a, counts_b, rule, peers=2):
    """C held out; A and B (and D) train with the given numbers of trades."""
    _mock_engine(monkeypatch)
    train_day, test_day = _dates(2)
    D = "2412.TW"
    counts = [counts_a, counts_b] + ([0] if peers == 3 else [])
    names = [A, B] + ([D] if peers == 3 else [])
    sessions = {name: {train_day: [(0, 10, 100)] * n, test_day: []} for name, n in zip(names, counts)}
    sessions[C] = {train_day: [], test_day: [(0, 5, 100)]}
    r = cross.cross_symbol_walk_forward(sessions, train_sessions=1, test_sessions=1,
                                        min_train_trades=5, peer_rule=rule)
    return r, r["folds"][0]["held_out_results"][C]


@pytest.mark.parametrize("a,b,each,pooled", [
    (5, 5, True, True), (8, 2, False, True), (10, 0, False, True),
    (9, 0, False, False), (4, 5, False, False)])
def test_pooled_rule_sums_peer_trades_against_min_times_peers(monkeypatch, a, b, each, pooled):
    for rule, expected in (("each", each), ("pooled", pooled)):
        _, target = _peer_counts_case(monkeypatch, a, b, rule)
        assert (target["status"] != "insufficient_peer_training_trades") is expected


def test_pooled_denominator_counts_peers_without_trades(monkeypatch):
    # Three peers (one with none) need 15 in total: 10 + 4 + 0 is short.
    r, target = _peer_counts_case(monkeypatch, 10, 4, "pooled", peers=3)
    assert target["status"] == "insufficient_peer_training_trades"
    assert target["total_peer_train_trades"] == 14 and target["active_peer_count"] == 2
    assert r["min_total_peer_train_trades"] == 15
    r, target = _peer_counts_case(monkeypatch, 10, 0, "pooled")
    assert target["active_peer_count"] == 1 and target["largest_peer_trade_share"] == "1.0000"
    assert r["peer_rule"] == "pooled" and r["ranking_method"] == "pooled_mean_net_bps"
    assert "below_minimum_train_symbols" not in target and "min_train_trades_per_peer" not in r


def test_pooled_ranking_weights_every_trade_equally(monkeypatch):
    """Peers: 8 trades at +1 bps and 2 at -1 bps for the alternative.
    Stock-equal ranking gives 0 (baseline wins the tie); trade-weighted
    gives +0.6 bps, so the alternative is chosen."""
    _mock_engine(monkeypatch)
    train_day, test_day = _dates(2)
    sessions = {A: {train_day: [(0, 100, 1000)] * 8, test_day: []},
                B: {train_day: [(0, -100, 1000)] * 2, test_day: []},
                C: {train_day: [], test_day: [(0, 5, 100)]}}
    each = cross.cross_symbol_walk_forward(sessions, train_sessions=1, test_sessions=1, min_train_trades=1)
    pooled = cross.cross_symbol_walk_forward(sessions, train_sessions=1, test_sessions=1,
                                             min_train_trades=1, peer_rule="pooled")
    assert each["folds"][0]["held_out_results"][C]["selected_strategy"] == BASELINE
    target = pooled["folds"][0]["held_out_results"][C]
    assert target["selected_strategy"] == ALT and Decimal(target["peer_training_score_bps"]) == Decimal("0.6")


def test_default_rule_is_v1_and_unknown_rule_is_refused(monkeypatch):
    _mock_engine(monkeypatch)
    train_day, test_day = _dates(2)
    sessions = {A: {train_day: [(0, 1, 100)] * 3, test_day: [(0, 1, 100)]},
                B: {train_day: [(0, 1, 100)] * 3, test_day: [(0, 1, 100)]}}
    settings = {"train_sessions": 1, "test_sessions": 1, "min_train_trades": 2}
    assert (cross.cross_symbol_walk_forward(sessions, **settings)
            == cross.cross_symbol_walk_forward(sessions, peer_rule="each", **settings))
    with pytest.raises(ValueError):
        cross.cross_symbol_walk_forward(sessions, peer_rule="any", **settings)


def test_every_fold_v1_evaluates_v2_also_evaluates(monkeypatch):
    _mock_engine(monkeypatch)
    import random
    rng = random.Random(7)
    days = _dates(30)
    sessions = {s: {d: [(rng.randint(-50, 50), rng.randint(-50, 50), 100)] * rng.choice([0, 0, 1, 2]) for d in days}
                for s in (A, B, C)}
    settings = {"train_sessions": 5, "test_sessions": 2, "min_train_trades": 2}
    each = cross.cross_symbol_walk_forward(sessions, **settings)
    pooled = cross.cross_symbol_walk_forward(sessions, peer_rule="pooled", **settings)
    for f1, f2 in zip(each["folds"], pooled["folds"]):
        for s in (A, B, C):
            if f1["held_out_results"][s]["status"] != "insufficient_peer_training_trades":
                assert f2["held_out_results"][s]["status"] != "insufficient_peer_training_trades"
