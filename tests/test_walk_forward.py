from datetime import date, datetime, time, timedelta
import hashlib
import json

import pytest

from app.day_trader import walk_forward as wf
from app.services.freshness import TAIPEI
from scripts import check_intraday_walk_forward as cli
from tests.test_holding_periods import sample


def _dates(n):
    return [date(2024, 4, 1) + timedelta(days=i) for i in range(n)]


def _row(day, stress_pnl, *, zero=None):
    signal = datetime.combine(day, time(10), TAIPEI)
    return {
        "signal_end": signal.isoformat(),
        "exit_end": (signal + timedelta(minutes=5)).isoformat(),
        "tick_costs_by_slippage_bps": {
            str(bps): {"status": "modeled", "net_twd": str(stress_pnl if bps or zero is None else zero)}
            for bps in (0, 5, 10)
        },
    }


def _inject(monkeypatch):
    def injected(symbol, day, values):
        strategies = {"fixed_60m": [], "next_bar": []}
        if values is not None:
            control, candidate = values
            strategies["fixed_60m"].append(_row(day, control))
            strategies["next_bar"].append(_row(day, candidate, zero=candidate + 1000))
        n = len(strategies["fixed_60m"])
        return {"candidate_signals": n, "missing_strategy": 0, "unmodeled_costs": 0,
                "matched_signals": n}, strategies
    monkeypatch.setattr(wf, "_daily_strategies", injected)


def test_no_lookahead_uses_prior_stress_pnl_and_does_not_reuse_test_dates(monkeypatch):
    _inject(monkeypatch)
    a,b,c,d,e,f,unused = _dates(7)
    rows = {a: (10, -10), b: (10, -10), c: (0, 200), d: (0, 200),
            e: (100, -100), f: (100, -100), unused: (0, 10000)}
    args = {"train_sessions": 2, "test_sessions": 2, "min_train_trades": 2}
    report = wf.walk_forward("2330.TW", rows, **args)
    first, second = report["folds"]
    assert first["train_dates_taipei"] == [a.isoformat(), b.isoformat()]
    assert first["test_dates_taipei"] == [c.isoformat(), d.isoformat()]
    assert second["train_dates_taipei"] == first["test_dates_taipei"]
    assert second["test_dates_taipei"] == [e.isoformat(), f.isoformat()]
    assert first["selected_strategy"] == "fixed_60m"
    assert second["selected_strategy"] == "next_bar"
    pooled = report["pooled_out_of_sample"]
    assert pooled["selected"]["10"]["trades"] == pooled["baseline"]["10"]["trades"] == 4
    assert pooled["selected"]["10"]["net_twd"] == "-200"
    assert pooled["net_delta_twd_by_slippage_bps"]["10"] == "-400"
    assert not report["tradable"]
    changed = wf.walk_forward("2330.TW", {**rows, e: (10000, -10000), f: (10000, -10000)}, **args)
    assert changed["folds"][0] == first
    assert changed["folds"][1]["selected_strategy"] == second["selected_strategy"]


def test_tie_prefers_baseline_and_incomplete_fold_is_not_used(monkeypatch):
    _inject(monkeypatch)
    days = _dates(4)
    r = wf.walk_forward("2330.TW", {d: (1, 1) for d in days}, train_sessions=1,
                        test_sessions=2, min_train_trades=1)
    fold, = r["folds"]
    assert fold["selected_strategy"] == "fixed_60m"
    assert fold["test_dates_taipei"] == [d.isoformat() for d in days[1:3]]
    assert r["unused_trailing_dates_taipei"] == [days[-1].isoformat()]


def test_missing_train_and_missing_test_are_distinct(monkeypatch):
    _inject(monkeypatch)
    a,b,c = _dates(3)
    r = wf.walk_forward("2330.TW", {a: None, b: (1, 2), c: None},
                        train_sessions=1, test_sessions=1, min_train_trades=1)
    assert [f["status"] for f in r["folds"]] == ["insufficient_training_trades", "no_matched_test_trades"]
    assert r["folds"][0]["test_matched_trades"] == 1
    assert r["pooled_out_of_sample"]["net_delta_twd_by_slippage_bps"]["10"] is None


def test_exercises_real_engines_with_chronological_bars():
    first = sample()
    key = first[0].timestamp.date()
    next_day = key + timedelta(days=1)
    second = [type(bar)(bar.timestamp + timedelta(days=1), bar.open, bar.high,
                        bar.low, bar.close, bar.volume) for bar in first]
    r = wf.walk_forward("2330.TW", {next_day: second, key: first}, train_sessions=1,
                        test_sessions=1, min_train_trades=1)
    assert r["folds"][0]["status"] == "evaluated"
    assert r["folds"][0]["test_matched_trades"] == 1
    assert r["pooled_out_of_sample"]["selected"]["10"]["trades"] == 1
    assert r["cohort_totals"]["matched_signals"] == 2
    with pytest.raises(ValueError, match="outside"):
        wf.walk_forward("2330.TW", {next_day: first})
    with pytest.raises(ValueError, match="positive"):
        wf.walk_forward("2330.TW", {}, test_sessions=0)


def test_cli_requires_contiguous_months_and_records_reference_coverage(monkeypatch, tmp_path):
    def stub(archive, official, month, symbol):
        assert archive == tmp_path / "2330.csv"
        assert official == tmp_path / f"2330-{month}.json"
        assert symbol == "2330"
        return {}, {month + "-01": "fixture rejection"}, 21
    monkeypatch.setattr(cli, "validated_sessions", stub)
    report = cli.evaluate(tmp_path, "2330", ["2024-12", "2025-01"])
    assert report["reference_sessions"] == 42
    assert report["accepted_sessions"] == 0
    assert report["folds"] == []
    assert len(report["rejected_sessions"]) == 2
    with pytest.raises(ValueError, match="consecutive"):
        cli.evaluate(tmp_path, "2330", ["2024-03", "2024-05"])
    with pytest.raises(ValueError, match="YYYY-MM"):
        cli.evaluate(tmp_path, "2330", ["2024-3"])


def test_offline_runner_checks_real_file_shapes_and_fails_closed_on_html(tmp_path, monkeypatch):
    days = _dates(4)
    rows = ["Datetime,Open,High,Low,Close,Volume"]
    for day in days[:3]:
        start = datetime.combine(day, time(9), TAIPEI)
        for i in range(53):
            values = "100,103,99,102,200" if i == 21 else "100,101,99,100,100"
            rows.append(f"{start + timedelta(minutes=5*i)},{values}")
    archive = tmp_path / "2330.csv"
    archive.write_text("\n".join(rows) + "\n")
    monkeypatch.setitem(cli.ARCHIVE_SHA256, "2330", hashlib.sha256(archive.read_bytes()).hexdigest())
    reference = tmp_path / "2330-2024-04.json"
    reference.write_text(json.dumps({
        "stat": "OK", "title": "113年04月 2330 台積電", "date": "20240401",
        "fields": ["日期", "開盤價", "最低價", "最高價"],
        "data": [[f"113/04/{d.day:02d}", "100", "99", "103"] for d in days],
    }))
    r = cli.evaluate(tmp_path, "2330", ["2024-04"], train_sessions=1,
                     test_sessions=1, min_train_trades=1)
    assert r["reference_sessions"] == 4 and r["accepted_sessions"] == 3
    assert r["rejected_sessions"] == {days[-1].isoformat(): "missing or duplicate five-minute interval"}
    assert [f["status"] for f in r["folds"]] == ["evaluated", "evaluated"]
    assert r["pooled_out_of_sample"]["baseline"]["10"]["trades"] == 2
    reference.write_text("<html>access denied</html>")
    with pytest.raises(ValueError, match="expected JSON"):
        cli.evaluate(tmp_path, "2330", ["2024-04"])
