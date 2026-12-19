import json
from datetime import datetime, timedelta
from decimal import Decimal

from app.services.freshness import TAIPEI
from app.trading import live_entry_risk as risk
from app.trading.performance_stats import RealizedEvent, summarize_realized_pnl


def report(pnls):
    t0 = datetime(2026, 12, 1, 13, 30, tzinfo=TAIPEI)
    events = [RealizedEvent(t0 + timedelta(days=i), Decimal(p)) for i, p in enumerate(pnls)]
    return {'status': 'ok', 'realized_events': summarize_realized_pnl(events), 'anomalies': []}


def test_no_history_allows_buys():
    assert risk.evaluate(report([]))['would_block_buys'] is False


def test_drawdown_at_threshold_would_block():
    verdict = risk.evaluate(report(['5000', '-6000', '4000', '-13000']))
    assert verdict['would_block_buys'] and verdict['reasons'] == ['drawdown']  # down 15,000 from 5,000
    assert risk.evaluate(report(['2000', '-9999']))['would_block_buys'] is False
    assert risk.evaluate(report(['2000', '-10000']))['reasons'] == ['drawdown']


def test_three_losing_days_would_block_and_a_win_resets():
    assert risk.evaluate(report(['-10', '-10', '-10']))['reasons'] == ['losing_sessions']
    assert risk.evaluate(report(['-10', '-10', '5', '-10']))['would_block_buys'] is False


def test_unavailable_report_and_errors_never_raise(monkeypatch):
    assert risk.evaluate({'status': 'integrity_error', 'reason': 'row_changed'}) == {
        'status': 'unavailable', 'reason': 'row_changed'}
    assert risk.evaluate({'status': 'integrity_error', 'reason': 'secret text'})['reason'] == 'report'
    assert risk.shadow('') == {'status': 'unavailable', 'reason': 'no_owner'}
    from app.trading import live_performance
    monkeypatch.setattr(live_performance, 'read_live_performance', lambda owner: 1 / 0)
    assert risk.shadow('Uowner') == {'status': 'unavailable', 'reason': 'error'}


def test_verdict_has_no_amounts():
    verdict = risk.evaluate(report(['5000', '-16000']))
    text = json.dumps(verdict)
    assert '16000' not in text and '11000' not in text and '5000' not in text
