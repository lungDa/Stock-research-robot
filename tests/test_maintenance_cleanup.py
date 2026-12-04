"""Regression tests: cleanup must fail closed before touching persistent data."""
import pytest
from jobs import maintenance

def test_cleanup_blocks_when_maintenance_enabled(monkeypatch):
    calls=[]
    def blocked():
        calls.append('guard')
        raise SystemExit(75)
    monkeypatch.setattr(maintenance,'assert_writable',blocked)
    monkeypatch.setattr(maintenance,'init_db',lambda: calls.append('init'))
    with pytest.raises(SystemExit) as exc:
        maintenance.run()
    assert exc.value.code==75
    assert calls==['guard']

def test_cleanup_starts_with_guard_before_database_init(monkeypatch):
    calls=[]
    def guard():
        calls.append('guard')
        raise SystemExit(75)
    monkeypatch.setattr(maintenance,'assert_writable',guard)
    monkeypatch.setattr(maintenance,'init_db',lambda: calls.append('init'))
    with pytest.raises(SystemExit):
        maintenance.run()
    assert 'init' not in calls


def test_old_ranking_acceptance_markers_are_pruned_without_touching_scheduler_records(monkeypatch):
    import time
    from app.db import get, put
    from jobs import maintenance
    old = "jobs:scheduled_report_acceptance:2026-10-01:evening"
    recent = "jobs:scheduled_report_acceptance:2026-10-15:evening"
    old_github = "jobs:github_ranking_latest:2026-10-01:evening"
    recent_github = "jobs:github_ranking_latest:2026-10-15:evening"
    previous = "jobs:scheduled_report:2026-10-01:evening"
    now = time.time()
    monkeypatch.setattr(maintenance, "assert_writable", lambda: None)
    put(old, {"at": now - 31 * 86400})
    put(recent, {"at": now - 29 * 86400})
    put(old_github, {"at": now - 31 * 86400})
    put(recent_github, {"at": now - 29 * 86400})
    put(previous, {"at": now - 31 * 86400})
    maintenance.run()
    assert get(old) is None and get(recent) is not None and get(previous) is not None
    assert get(old_github) is None and get(recent_github) is not None
