from app.db import init_db, budget_used
from app.services import finmind_budget as fb
from app.services.data_queue import source_slot
from app.services.freshness import local_now


def test_caps_stay_well_inside_the_measured_hourly_limit():
    assert fb.HOURLY <= 600 // 2 and fb.DEFENSIVE <= fb.BACKGROUND <= fb.DAILY <= fb.HOURLY + 20
    from jobs import refresh_defensive_history as history
    from app.api import trade
    assert history.FINMIND_DAILY == trade.FINMIND_DAILY_CAP == fb.DAILY and history.DEFENSIVE_DAILY == fb.DEFENSIVE


def test_every_finmind_slot_also_takes_the_hour(monkeypatch):
    init_db()
    monkeypatch.setattr(fb, 'HOURLY', 2)
    hour = 'finmind:hour:' + local_now().strftime('%Y-%m-%dT%H')
    before = budget_used(hour)
    day = 'finmind:' + str(local_now().date())
    used_day = budget_used(day)
    results = [source_slot('finmind', 10_000) for _ in range(3)]
    if before >= 2:
        assert results == [False] * 3
    else:
        assert results[-1] is False and budget_used(hour) == 2
    assert budget_used(day) - used_day == 3                     # The day counts first (conservative).
    assert source_slot('mopsfin', 10_000) is True                # Other sources have no hourly guard.


def test_a_refused_day_never_spends_the_hour():
    init_db()
    hour = 'finmind:hour:' + local_now().strftime('%Y-%m-%dT%H')
    before = budget_used(hour)
    assert source_slot('finmind', 0) is False
    assert budget_used(hour) == before
