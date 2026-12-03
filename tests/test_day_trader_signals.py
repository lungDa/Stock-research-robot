from datetime import datetime, timedelta, timezone
from decimal import Decimal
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
    assert signal['backtest']['pending_next_bar'] == 1
    assert signal['tradable'] is False and report['execution_allowed'] is False
    assert report['factors'] == baseline['factors'] and report['input_digest'] != baseline['input_digest']
    for changes in ({'completed': False}, {'end': rows[-2]['end']}, {'symbol': '6488.TWO'},
                    {'low': 106}, {'end': (NOW + timedelta(days=1)).isoformat()}):
        bad = {**snapshot, 'bars': rows[:-1] + [{**rows[-1], **changes}]}
        assert agent.research(**args, intraday_replay=bad)['intraday_replay']['signal'] == 'INSUFFICIENT_DATA'


def test_historical_breakout_costs_and_execution_bar():
    from app.day_trader.replay import replay
    from tests.test_agent_research import DOC, NOW, Q

    start = NOW.replace(hour=1, minute=5)
    rows = [dict(symbol=Q['symbol'], completed=True, end=(start + i * timedelta(minutes=5)).isoformat(),
                 open=100, high=101, low=99, close=100, volume=10000) for i in range(22)]
    rows[20].update(high=105, close=104, volume=20000)
    rows[21].update(open=110, high=111, low=109, close=111)
    def run(history, kind='STOCK'):
        snapshot = {'symbol': Q['symbol'], 'bars': history, 'source_url': 'https://www.twse.com.tw/fixture'}
        return replay(Q['symbol'], snapshot, NOW, DOC.get, asset_type=kind)
    assert run(rows[:21])['backtest']['pending_next_bar'] == 1
    assert not run(rows[:21])['backtest']['trades']
    outcomes = run(rows)['backtest']
    trade, = outcomes['trades']
    assert (trade['entry_price'], trade['exit_price']) == (110, 111)
    assert (trade['gross_twd'], trade['broker_fees_twd'], trade['sell_tax_twd'], trade['net_twd']) == ('1000', '315', '333', '352')
    from decimal import Decimal
    costs = trade['net_twd_by_slippage_bps_per_side']
    assert Decimal(costs['5']) == Decimal('241.50')
    assert Decimal(costs['10']) == Decimal('131')
    assert outcomes['pending_next_bar'] == 0
    flat, = run(rows[:-1] + [{**rows[-1], 'close': 110}])['backtest']['trades']
    assert flat['signal_end'] == trade['signal_end'] and flat['net_twd'] == '-644'
    illiquid = run(rows[:-1] + [{**rows[-1], 'volume': 0}])['backtest']
    assert illiquid['skipped_zero_volume'] == 1 and illiquid['trades'] == []
    assert 'backtest' not in run(rows, 'ETF')


def test_stock_replay_integrates_atr_without_enabling_execution():
    from app.day_trader.replay import replay
    from tests.test_agent_research import DOC, NOW, Q
    from tests.test_holding_periods import sample

    rows = [
        {"symbol": Q["symbol"], "completed": True,
         "end": NOW.replace(hour=1, minute=10, second=0, microsecond=0)
         + timedelta(minutes=5 * i),
         "open": bar.open, "high": bar.high, "low": bar.low,
         "close": bar.close, "volume": bar.volume}
        for i, bar in enumerate(sample())
    ]
    for row in rows:
        row["end"] = row["end"].isoformat()
    snapshot = {"symbol": Q["symbol"], "source_url": "https://www.twse.com.tw/fixture",
                "bars": rows}
    stock = replay(Q["symbol"], snapshot, NOW, DOC.get, asset_type="STOCK")
    assert stock["tradable"] is stock["atr_exits"]["tradable"] is False
    assert all(len(trades) == 1 for trades in stock["atr_exits"]["variants"].values())
    next_bar, = stock["backtest"]["trades"]
    assert next_bar["tick_costs_by_slippage_bps"]["0"]["status"] == "modeled"
    trailing = stock["atr_trailing_exits"]
    assert trailing["tradable"] is False
    assert all(len(trades) == 1 for trades in trailing["variants"].values())
    etf = replay(Q["symbol"], snapshot, NOW, DOC.get, asset_type="ETF")
    metrics = stock["exit_performance"]
    assert metrics["tradable"] is False
    assert metrics["cohort"]["matched_signals"] == 1
    assert all(len(panel) == 23 for panel in metrics["by_slippage_bps_per_side"].values())
    summary = metrics["by_slippage_bps_per_side"]["0"]["next_bar"]
    assert Decimal(summary["net_twd"]) == Decimal(next_bar["tick_costs_by_slippage_bps"]["0"]["net_twd"])
    assert not {"backtest", "atr_exits", "atr_trailing_exits", "exit_performance"} & etf.keys()
