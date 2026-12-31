"""Build hypothetical close-based swing actions from a verified risk archive."""
from datetime import date, datetime, time
from math import isfinite
import re

import pandas as pd

from app.db import get_many
from app.services.defensive_model import (
    BENCHMARK_WEIGHTS, HOLDING_SESSIONS, LOOKBACK_YEARS, backtest, compare_risk_policies,
)
from app.services.defensive_regime import regime_at
from app.services.defensive_notifications import RISK_SNAPSHOT
from app.services.defensive_research import market_context
from app.services.freshness import TAIPEI
from app.services.limit_fills import opening_states, without_limits
from app.trading.return_costs import asset_type_for

LABELS = {'buy': '建議買進', 'hold': '持續持有', 'watch': '觀望',
          'reduce': '建議減碼', 'exit': '建議退場'}


def swing_action(close, ma20, ma60, risk, holding):
    if any(not isfinite(value) for value in (close, ma20, ma60)):
        return 'watch'
    if holding:
        if close < ma60:
            return 'exit'
        if close < ma20 or risk == 4:
            return 'reduce'
        return 'hold'
    if risk in (2, 3) and close > ma20 > ma60:
        return 'buy'
    return 'watch'


def report(symbol, now, *, holding=False, benchmark='combined'):
    if not re.fullmatch(r'\d{4,6}[A-Z]?\.(TW|TWO)', symbol):
        raise ValueError('expected a Taiwan stock symbol with exchange suffix')
    if now.tzinfo is None:
        raise ValueError('timezone-aware clock required')
    if benchmark not in ('combined', *BENCHMARK_WEIGHTS):
        raise ValueError('unsupported benchmark')
    if benchmark == symbol:
        return {'state': 'self_benchmark', 'symbol': symbol}
    docs, end, closes, _ = market_context(now, symbol)
    if end is None:
        return {'state': 'calendar_missing', 'symbol': symbol}
    history = docs.get('defensive:adjusted:' + symbol, {})
    if not history.get('rows'):
        return {'state': 'stock_history_missing', 'symbol': symbol}
    days = closes.strftime('%Y-%m-%d')
    bars = {row['date']: row for row in history['rows']}
    prices = pd.Series({day: row['close'] for day, row in bars.items()}, dtype=float).reindex(days)
    ma20 = prices.rolling(20).mean()
    ma60 = prices.rolling(60).mean()
    keys = [f'{RISK_SNAPSHOT}:session:{day}' for day in days]
    index_rows = docs.get('defensive:tw_indices', {}).get('rows', {})
    sessions = list(days)
    signals = {}
    management = {}
    levels = {}
    for offset in range(0, len(keys), 80):
        observed = get_many(keys[offset:offset + 80])
        for key, risk in observed.items():
            day = key.rsplit(':', 1)[-1]
            level = (risk.get('level') if benchmark == 'combined'
                     else risk.get('benchmark_levels', {}).get(benchmark))
            if (risk.get('verified') is not True or risk.get('session_date') != day
                    or type(level) is not int or not 0 <= level <= 4):
                continue
            try:
                stamp = datetime.fromisoformat(risk['observed_at'])
                if stamp.tzinfo is None:
                    continue
                stamp = stamp.astimezone(TAIPEI)
            except (KeyError, ValueError, TypeError):
                continue
            if stamp.date().isoformat() != day or stamp.time() < time(13, 30) or stamp > now:
                continue
            levels[day] = level
            action = swing_action(prices[day], ma20[day], ma60[day], level, holding=False)
            management[stamp] = swing_action(prices[day], ma20[day], ma60[day], level, holding=True)
            if action == 'buy':
                signals[stamp] = {'action': action, 'level': level, 'benchmark': benchmark,
                                  'regime': regime_at(index_rows, sessions, stamp),
                                  'regime_descriptive': regime_at(index_rows, sessions, stamp, strict=False)}

    opens = pd.DatetimeIndex([datetime.combine(date.fromisoformat(day), time(9), TAIPEI)
                              for day in days])
    opening_prices = pd.Series([bars.get(day, {}).get('open') for day in days], index=opens, dtype=float)
    # Keep the full exchange index. Missing bars suppress affected trades, not sessions.
    asset_type = asset_type_for(symbol)

    # Archives written before raw rows were kept cannot be checked: say so, keep the old fills.
    raw_rows = history.get('raw_rows')
    states = (opening_states(sessions, raw_rows, history.get('adjustment_events') or [], asset_type)
              if raw_rows else None)

    def simulate(position_signals, run=backtest, limit_states=states):
        return {str(years): {str(duration): run(
            opening_prices, signals, closes[-1], years, duration,
            allow_missing_opens=True, management=position_signals, asset_type=asset_type,
            limit_states=limit_states,
        ) for duration in HOLDING_SESSIONS} for years in LOOKBACK_YEARS}

    def with_control(position_signals):
        """Each trial carries the same run with limit-locked opens filled, to show the difference."""
        trials = simulate(position_signals)
        if states is None:
            return trials
        control = simulate(position_signals, limit_states=without_limits(states))
        for years, by_days in trials.items():
            for days_held, trial in by_days.items():
                other = control[years][days_held]
                trial['without_limit_rules'] = {
                    'trades': other['summary']['count'],
                    'net_summary_by_slippage_bps': other['net_summary_by_slippage_bps']}
        return trials

    today = str(end)
    action = (swing_action(prices[today], ma20[today], ma60[today], levels.get(today), holding)
              if today in levels else 'watch')
    return {
        'state': 'evaluated', 'symbol': symbol, 'as_of': today, 'benchmark': benchmark,
        'action': action, 'label': LABELS[action], 'risk_level': levels.get(today),
        'verified_risk_sessions': len(levels), 'entry_signals': len(signals),
        'limit_rules': 'daily_open_10pct' if states is not None else 'unavailable',
        'backtests': with_control(None), 'managed_backtests': with_control(management),
        'risk_policy_comparison': {'fixed': simulate(None, compare_risk_policies),
                                   'managed': simulate(management, compare_risk_policies)},
        'limitations': [
            '僅採本系統曾保存的已驗證收盤風險，早期日期缺檔時不產生歷史訊號。',
            '持倉管理模式首次減碼賣出原持倉 50%，剩餘部位依退場訊號或持有期出場。進場規則使用所選基準的風險紀錄。',
            '單一基準只採當時的單指標跌幅門檻。早期未保存單基準等級的觀測不納入獨立回測。',
            '使用資料源目前提供的還原日線，未核對歷史版本修訂或逐日財報公布時點。',
            '多空分類為電子類指數趨勢（收盤相對 60 日均線與均線 20 日斜率），不是整體大盤；'
            '嚴格模式只用訊號當時已觀測到的指數收盤，補抓的歷史資料歸為未知。',
            '風控對照（連虧 3 筆或回撤 10% 後暫停 20 個交易日）為研究參數，不是實單設定。',
            '只能回測目前仍有資料的股票，已下市的股票不在內（幸存者偏誤），跨股票彙整的績效可能偏高。',
            *(['這檔的歷史檔沒有原始價格，未套用漲跌停成交限制。'] if states is None else []),
        ],
    }
