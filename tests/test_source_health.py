"""Per-data-use health records for external sources and the warning check."""
import pytest

from app.db import get, put
from app.services import source_health as sh
from jobs import check_source_health as check

DAY = 86400


def test_record_counts_and_streaks():
    sh.record("fundamentals:x", "fail", "ReadTimeout", now=1000)
    sh.record("fundamentals:x", "fail", "ConnectionError", now=2000)
    s = get("source_health:fundamentals:x")
    assert s["consecutive_failures"] == 2 and s["last_error"] == "ConnectionError" and s["first_seen_at"] == 1000
    sh.record("fundamentals:x", "ok", now=3000)
    s = get("source_health:fundamentals:x")
    assert s["consecutive_failures"] == 0 and s["last_ok_at"] == 3000 and s["counts"] == {"fail": 2, "ok": 1}
    with pytest.raises(ValueError):
        sh.record("x", "maybe")


def test_record_never_raises(monkeypatch):
    monkeypatch.setattr(sh, "put_many", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    sh.record("disclosures:material:TWO", "ok")


def test_problems_by_streak_and_by_age_with_a_grace_period():
    now = 10 * DAY
    sh.record("disclosures:material:TWO", "fail", "ReadTimeout", now=now - 60)
    assert sh.problems(now) == []                      # one failure is fine
    assert "disclosures:material:TWO" in sh.known_sources() and "universe:TWO" in sh.known_sources()
    sh.record("disclosures:material:TWO", "fail", "ReadTimeout", now=now - 30)
    sh.record("disclosures:material:TWO", "fail", "ReadTimeout", now=now - 10)
    assert sh.problems(now) == [("disclosures:material:TWO", "consecutive_failures=3")]
    sh.record("catalog:TWO", "stale_fallback", "ReadTimeout", now=now - 4 * DAY)
    sh.record("catalog:TWO", "ok", now=now - 4 * DAY + 1)
    sh.record("catalog:TWO", "partial", now=now)
    assert ("catalog:TWO", "no_full_success_72h") in sh.problems(now)
    sh.record("universe:TWO", "partial", now=now - 3600)  # new source: grace period
    assert all(name != "universe:TWO" for name, _ in sh.problems(now))


def test_check_prints_warnings_without_failing(capsys):
    for t in (1, 2, 3):
        sh.record("disclosures:insider:TWO", "fail", "ReadTimeout", now=t)
    check.main()
    out = capsys.readouterr().out
    assert "::warning title=外部資料來源::disclosures:insider:TWO consecutive_failures=3" in out
    assert "'status': 'degraded'" in out


def test_check_fails_only_when_records_are_unreadable(monkeypatch, capsys):
    monkeypatch.setattr(sh, "problems", lambda: (_ for _ in ()).throw(RuntimeError("db")))
    with pytest.raises(SystemExit):
        check.main()
    assert "RuntimeError" in capsys.readouterr().out



def test_universe_reused_for_a_week_is_not_flagged():
    now = 30 * DAY
    sh.record("universe:TW", "ok", now=now - 6 * DAY)
    assert sh.problems(now, names=["universe:TW"]) == []
    assert sh.problems(now + 2 * DAY, names=["universe:TW"]) == [("universe:TW", "no_full_success_180h")]


def test_unknown_names_are_never_printed(capsys):
    sh.record("bad\n::error::x", "fail", now=1)
    sh.record("bad\n::error::x", "fail", now=2)
    sh.record("bad\n::error::x", "fail", now=3)
    check.main()
    assert "::error::" not in capsys.readouterr().out
