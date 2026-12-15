from contextlib import contextmanager
from datetime import date, datetime, timedelta

from app.day_trader import intraday as minute
from jobs import spark_intraday as job
from app.services.freshness import TAIPEI


def bars(day='2026-12-15', count=270, *, close=101.0):
    start = datetime.fromisoformat(day + 'T09:01:00+08:00')
    out = []
    for i in range(count):
        at = start + timedelta(minutes=i)
        price = 100.0 + (i % 5) * 0.1
        last = close if i == count - 1 else price
        out.append({'time': at.isoformat(), 'open': price, 'high': max(price + 0.5, last), 'low': price - 0.5,
                    'close': last, 'volume_raw': 10})
    return out


def test_summary_and_score_from_full_session():
    s = minute.summarize(bars(), '2026-12-15')
    assert s['bars'] == 270 and s['last'].startswith('2026-12-15T13:30')
    assert minute.verified(s, '2026-12-15', 101.0)
    value, checks = minute.score(s)
    assert [c['metric'] for c in checks] == ['close_vwap', 'close_position', 'range_pct', 'late_strength']
    assert 0 <= value <= 100 and all(type(c['passed']) is bool for c in checks)


def test_incomplete_or_other_day_bars_are_rejected():
    assert minute.summarize(bars(count=200), '2026-12-15') is None
    assert minute.summarize(bars('2026-12-14'), '2026-12-15') is None
    broken = bars()
    broken[5] = {**broken[5], 'volume_raw': -1}
    assert minute.summarize(broken, '2026-12-15') is None


def test_verification_needs_official_close_and_date():
    s = minute.summarize(bars(), '2026-12-15')
    assert not minute.verified(s, '2026-12-15', 101.5)
    assert not minute.verified(s, '2026-12-14', 101.0)
    assert not minute.verified({**s, 'source': 'other'}, '2026-12-15', 101.0)
    assert not minute.verified(s, '2026-12-15', None)


def test_session_date_before_and_after_close():
    prev = lambda d: d - timedelta(days=1)
    open_day = lambda d: True
    assert job.session_date(datetime(2026, 12, 15, 13, 0, tzinfo=TAIPEI), is_session=open_day,
                            previous_session=prev) == date(2026, 12, 14)
    assert job.session_date(datetime(2026, 12, 15, 13, 50, tzinfo=TAIPEI), is_session=open_day,
                            previous_session=prev) == date(2026, 12, 15)
    assert job.session_date(datetime(2026, 12, 15, 15, 0, tzinfo=TAIPEI), is_session=lambda d: False,
                            previous_session=prev) == date(2026, 12, 14)


class FakeSession:
    def __init__(self, settings, log_dir=None):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def kline(self, symbol, period, start, end):
        self.calls.append((symbol, period, start, end))
        return (bars(start.isoformat()) if symbol == '2330.TW' else bars(start.isoformat(), 100)), 0


def ctx(stored, reserved):
    return {'get_many': lambda keys: {k: stored[k] for k in keys if k in stored},
            'put_many': lambda docs: stored.update(docs),
            'reserve': lambda key, cap: reserved.append((key, cap)) or True,
            'is_session': lambda d: True, 'previous': lambda d: d - timedelta(days=1),
            'now': lambda: datetime(2026, 12, 15, 14, 0, tzinfo=TAIPEI)}


def test_run_stores_only_complete_summaries_and_prints_no_symbols(monkeypatch):
    from app.providers import yuanta_spark as ys

    @contextmanager
    def pfx(env, failures):
        yield '/tmp/none.pfx'
    monkeypatch.setattr(ys, 'pfx_from_env', pfx)
    monkeypatch.setattr(ys.SparkSettings, 'from_env', classmethod(lambda cls, env, pfx_path=None: object()))
    stored, reserved = {}, []
    result = job.run({}, ctx=ctx(stored, reserved), session_factory=FakeSession,
                     symbols=['2330.TW', '6488.TWO'])
    assert result['state'] == 'ok' and result['stored'] == 1 and result['incomplete'] == 1
    assert list(stored) == ['intraday:minute:2026-12-15:2330.TW']
    assert reserved == [('spark:intraday:login:2026-12-15', 2)]
    assert 'TW' not in str({k: v for k, v in result.items() if k != 'session'})


def test_run_skips_login_when_up_to_date():
    stored = {'intraday:minute:2026-12-15:2330.TW': {'bars': 270}}
    reserved = []
    result = job.run({}, ctx=ctx(stored, reserved), session_factory=None, symbols=['2330.TW'])
    assert result['state'] == 'up_to_date' and reserved == []


def test_rerun_is_refused():
    assert job.run({'GITHUB_RUN_ATTEMPT': '2'}, ctx=ctx({}, []), symbols=[])['error'] == 'rerun_not_allowed'


def test_report_ranks_intraday_only_with_verified_summary(monkeypatch):
    from app.day_trader import reporting
    from app import db
    s = minute.summarize(bars('2026-12-14'), '2026-12-14')
    quotes = [{'symbol': '2330.TW', 'date': '2026-12-14', 'price': 101.0, 'rating': {'checks': []}},
              {'symbol': '2317.TW', 'date': '2026-12-14', 'price': 99.0, 'rating': {'checks': []}}]
    monkeypatch.setattr('app.services.watchlist.watches', lambda u: ['2330.TW', '2317.TW'])
    monkeypatch.setattr('app.services.research.quotes_for', lambda symbols: quotes)
    monkeypatch.setattr('app.services.multifactor.rated_many', lambda items, user: items)
    monkeypatch.setattr('app.services.freshness.market_usable', lambda q, *a: True)
    monkeypatch.setattr(db, 'get_many', lambda keys: {k: {**s} for k in keys})
    monkeypatch.setattr(reporting, 'put', lambda *a: None)
    report = reporting.refresh_cached('alice', '2026-12-14')
    assert [r['symbol'] for r in report['rankings']['intraday']] == ['2330.TW']
    assert report['skipped']['unverified_minute_bars'] == 1
    assert 'intraday' not in report['mode_status']
