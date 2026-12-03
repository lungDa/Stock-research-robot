"""Replay completed five-minute Taiwan bars from a caller-supplied historical snapshot."""
from decimal import Decimal
from datetime import datetime, time, timedelta
from math import isfinite

from app.agents.audit_policy import origin
from app.day_trader.atr_exits import compare_atr_exit_modes
from app.day_trader.holding_periods import compare_holding_periods
from app.day_trader.performance import summarize_exit_performance
from app.day_trader.signals import Bar, analyze
from app.day_trader.tick_costs import round_trip_tick_costs
from app.services.freshness import TAIPEI
from app.services.trading_calendar import session
from app.trading.fee_model import fee_breakdown


def breakout_outcomes(symbol, bars):
    trades = []
    pending = no_volume = 0
    for index in range(20, len(bars)):
        signal = analyze(symbol, bars[index - 20:index + 1])
        if signal['signal'] != 'BREAKOUT_WATCH':
            continue
        if index + 1 == len(bars):
            pending += 1
            continue
        following = bars[index + 1]
        if following.volume == 0:
            no_volume += 1
            continue
        buy = fee_breakdown(following.open, 1000, 'BUY', 'STOCK')
        sell = fee_breakdown(following.close, 1000, 'SELL', 'STOCK')
        sensitivity = {}
        for bps in (5, 10):
            fraction = Decimal(bps) / 10000
            entry = Decimal(str(following.open)) * (1 + fraction)
            exit_price = Decimal(str(following.close)) * (1 - fraction)
            entry_cash = fee_breakdown(entry, 1000, 'BUY', 'STOCK')['net_cash']
            exit_cash = fee_breakdown(exit_price, 1000, 'SELL', 'STOCK')['net_cash']
            sensitivity[str(bps)] = str(entry_cash + exit_cash)
        trade = {
            'net_twd_by_slippage_bps_per_side': sensitivity,
            'signal_end': bars[index].timestamp.isoformat(),
            'exit_end': following.timestamp.isoformat(),
            'entry_price': following.open, 'exit_price': following.close,
            'gross_twd': str(sell['gross'] - buy['gross']),
            'broker_fees_twd': str(buy['broker_fee'] + sell['broker_fee']),
            'sell_tax_twd': str(sell['transaction_tax']),
            'net_twd': str(sell['net_cash'] + buy['net_cash']),
        }
        costs = round_trip_tick_costs(symbol, following.timestamp, following.open, following.close, 1000)
        if costs is not None:
            trade['tick_costs_by_slippage_bps'] = costs
        trades.append(trade)
    return {'model': 'long_breakout_next_bar_open_to_close', 'shares': 1000,
            'cost_model': 'paper_standard_stock', 'slippage_bps': 0,
            'pending_next_bar': pending, 'skipped_zero_volume': no_volume,
            'trades': trades}


def replay(symbol, snapshot, now, read, *, asset_type=None):
    missing = {'scope': 'historical_5m_replay', 'signal': 'INSUFFICIENT_DATA', 'tradable': False}
    if not isinstance(snapshot, dict) or snapshot.get('symbol') != symbol:
        return missing
    if origin(snapshot.get('source_url')) not in {'twse.com.tw', 'tpex.org.tw', 'finmindtrade.com'}:
        return missing
    rows = snapshot.get('bars')
    if not isinstance(rows, list) or not 21 <= len(rows) <= 54:
        return missing
    bars = []
    try:
        for row in rows:
            if row['completed'] is not True or row['symbol'] != symbol:
                return missing
            end = datetime.fromisoformat(row['end'])
            if end.utcoffset() is None:
                return missing
            end = end.astimezone(TAIPEI)
            if (end > now or not time(9, 5) <= end.time() <= time(13, 30)
                    or end.minute % 5 or end.second or end.microsecond):
                return missing
            if bars and end - bars[-1].timestamp != timedelta(minutes=5):
                return missing
            values = [row[key] for key in ('open', 'high', 'low', 'close', 'volume')]
            if any(type(v) not in (float, int) or not isfinite(v) for v in values):
                return missing
            bars.append(Bar(end, *values))
        if session(end.date(), read) is not True:
            return missing
        signal = analyze(symbol, bars)
    except (ValueError, TypeError, KeyError, OverflowError):
        return missing
    if asset_type == 'STOCK':
        signal['backtest'] = breakout_outcomes(symbol, bars)
        signal['atr_exits'], signal['atr_trailing_exits'] = compare_atr_exit_modes(symbol, bars)
        signal['exit_performance'] = summarize_exit_performance(
            signal['backtest'], compare_holding_periods(symbol, bars),
            signal['atr_exits'], signal['atr_trailing_exits'],
        )
    return {**signal, 'scope': 'historical_5m_replay', 'as_of': end.isoformat(),
            'source_url': snapshot['source_url'], 'samples': len(bars)}
