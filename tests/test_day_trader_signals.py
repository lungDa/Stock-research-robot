from datetime import datetime, timedelta, timezone
import pytest
from app.day_trader.signals import Bar, analyze

def bars():
    start=datetime(2026,11,10,1,tzinfo=timezone.utc)
    return [Bar(start+timedelta(minutes=i*5),100,101,99,100,1000) for i in range(20)]

def test_breakout_is_research_only():
    b=bars()
    b.append(Bar(b[-1].timestamp+timedelta(minutes=5),101,105,100,104,2000))
    result=analyze("2330.TW",b)
    assert result["signal"]=="BREAKOUT_WATCH"
    assert result["tradable"] is False
    assert result["stop_reference"]==99

def test_no_signal_and_missing_data():
    b=bars()
    assert analyze("2330.TW",b)["signal"]=="INSUFFICIENT_DATA"
    b.append(Bar(b[-1].timestamp+timedelta(minutes=5),100,101,99,100,1000))
    assert analyze("2330.TW",b)["signal"]=="NO_SIGNAL"

def test_invalid_bars_rejected():
    b=bars()
    b.append(Bar(b[-1].timestamp,100,101,99,100,1000))
    with pytest.raises(ValueError): analyze("2330.TW",b)


def test_shadow_agent_replays_historical_five_minute_bars():
    from app.agents.supervisor import Supervisor
    from tests.test_agent_research import DOC, NOW, Q
    start = datetime(2026, 11, 26, 1, 5, tzinfo=timezone.utc)
    rows = [{'symbol': Q['symbol'], 'completed': True,
             'end': (start + i * timedelta(minutes=5)).isoformat(),
             'open': 100, 'high': 101, 'low': 99, 'close': 100, 'volume': 1000}
            for i in range(21)]
    rows[-1].update(high=105, close=104, volume=2000)
    snapshot = {'symbol': Q['symbol'], 'source_url': 'https://www.twse.com.tw/fixture', 'bars': rows}
    agent = Supervisor(enabled=True)
    args = dict(symbol=Q['symbol'], quote=Q, documents=DOC, now=NOW, is_admin=True)
    baseline = agent.research(**args)
    report = agent.research(**args, intraday_replay=snapshot)
    signal = report['intraday_replay']
    assert signal['signal'] == 'BREAKOUT_WATCH' and signal['scope'] == 'historical_5m_replay'
    assert signal['tradable'] is False and report['execution_allowed'] is False
    assert report['factors'] == baseline['factors'] and report['input_digest'] != baseline['input_digest']
    for changes in ({'completed': False}, {'end': rows[-2]['end']}, {'symbol': '6488.TWO'},
                    {'low': 106}, {'end': (NOW + timedelta(days=1)).isoformat()}):
        bad = {**snapshot, 'bars': rows[:-1] + [{**rows[-1], **changes}]}
        assert agent.research(**args, intraday_replay=bad)['intraday_replay']['signal'] == 'INSUFFICIENT_DATA'
