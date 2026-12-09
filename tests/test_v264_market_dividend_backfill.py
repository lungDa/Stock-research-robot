from jobs.v264_market_dividend_backfill import verified_symbols


def snapshot(now=1000):
    return ({'verified': True, 'at': now,
             'symbols': ['2330.TW', '2317.TW', '6488.TWO']},
            {'verified': True, 'at': now, 'stock_count': 3,
             'scope': 'TW_TWO_ORDINARY_STOCKS'})


def test_verified_snapshot_accepted():
    a, b = snapshot()
    assert verified_symbols(a, b, now=1001) == ['2317.TW', '2330.TW', '6488.TWO']


def test_unverified_snapshot_rejected():
    a, b = snapshot()
    a['verified'] = False
    assert verified_symbols(a, b, now=1001) == []


def test_stale_snapshot_rejected():
    a, b = snapshot()
    assert verified_symbols(a, b, now=1000 + 9 * 86400) == []


def test_mismatched_snapshot_rejected():
    a, b = snapshot()
    b['stock_count'] = 4
    assert verified_symbols(a, b, now=1001) == []


def test_duplicate_symbol_rejected():
    a, b = snapshot()
    a['symbols'][2] = '2330.TW'
    assert verified_symbols(a, b, now=1001) == []


def _install_universe(at, symbols):
    from app.db import put
    put('v26:universe:verified_symbols', {'at': at, 'verified': True, 'symbols': list(symbols)})
    put('v26:universe:audit', {'at': at, 'verified': True, 'stock_count': len(symbols),
                               'scope': 'TW_TWO_ORDINARY_STOCKS'})


def test_cursor_advances_when_audit_rewrites_timestamp(monkeypatch):
    """Regression: each run re-audits the universe with a new timestamp.

    Production logs showed cursor_before=0 on every run, so only the first
    batch was ever backfilled. The same symbol set must keep advancing.
    """
    import time
    from jobs import v264_market_dividend_backfill as job
    symbols = ['%04d.TW' % n for n in range(1000, 1050)]
    seen = []
    monkeypatch.setattr(job, 'refresh', lambda symbols, years, max_requests:
                        seen.append(list(symbols)) or {'state': 'finished', 'cash_requests': 1})
    now = time.time() - 60
    befores = []
    for i in range(3):
        _install_universe(now + i, symbols)
        befores.append(job.run()['cursor_before'])
    assert befores == [0, 20, 40]
    assert seen[1][0] == '1020.TW'


def test_cursor_resumes_by_symbol_when_universe_changes(monkeypatch):
    import time
    from jobs import v264_market_dividend_backfill as job
    monkeypatch.setattr(job, 'refresh', lambda symbols, years, max_requests:
                        {'state': 'finished', 'cash_requests': 1})
    now = time.time() - 60
    first = ['%04d.TW' % n for n in range(1000, 1050)]
    _install_universe(now, first)
    job.run()
    # A newly listed company sorts before the cursor; resume at 1020.TW, not 0.
    changed = sorted(first + ['1001.TWO'])
    _install_universe(now + 1, changed)
    result = job.run()
    assert changed[result['cursor_before']] == '1020.TW'


def test_cursor_does_not_advance_on_cooldown(monkeypatch):
    import time
    from jobs import v264_market_dividend_backfill as job
    monkeypatch.setattr(job, 'refresh', lambda symbols, years, max_requests: {'state': 'cooldown'})
    symbols = ['%04d.TW' % n for n in range(1000, 1050)]
    now = time.time() - 60
    for i in range(2):
        _install_universe(now + i, symbols)
        assert job.run()['cursor_before'] == 0


def test_cursor_holds_when_quota_cuts_the_batch_short(monkeypatch):
    import time
    from jobs import v264_market_dividend_backfill as job
    monkeypatch.setattr(job, 'refresh', lambda symbols, years, max_requests:
                        {'state': 'partial', 'cash_requests': 0, 'stop_reason': 'source_quota'})
    symbols = ['%04d.TW' % n for n in range(1000, 1050)]
    now = time.time() - 60
    _install_universe(now, symbols)
    result = job.run()
    assert result['advanced'] is False and result['cursor_after'] == 0


def test_cash_worker_reports_time_limit_when_budget_runs_out(monkeypatch):
    """Inner loops that stop on the deadline must surface time_limit."""
    import jobs.refresh_cash_dividends as cash
    real = cash.time.monotonic
    start = real()
    calls = {'n': 0}
    def clock():
        calls['n'] += 1
        # Plenty of time for setup, then the budget is gone.
        return start if calls['n'] < 4 else start + 1000
    monkeypatch.setattr(cash.time, 'monotonic', clock)
    monkeypatch.setattr(cash, 'universe', lambda: (['2330.TW', '2317.TW'], True))
    from app.db import put
    put('cashflow:catalog', {'at': __import__('time').time(), 'metric': 'x'})
    result = cash.run(symbols=['2330.TW'])
    assert result.get('stop_reason') == 'time_limit', result
