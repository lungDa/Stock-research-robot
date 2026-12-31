"""Point-in-time calculations for downside research on verified price series."""
from bisect import bisect_right
from dataclasses import dataclass, replace
from math import isfinite

import pandas as pd

from app.services.defensive_regime import REGIMES
from app.services.limit_fills import DOWN, STATES, UNKNOWN, UP
from app.trading.performance_stats import summarize_returns
from app.trading.return_costs import (
    SLIPPAGE_BPS, ExitLeg, assumptions as cost_assumptions, proportional_net_return,
)


BENCHMARK_WEIGHTS = {
    'tw_electronics': .30,
    'tw_semiconductors': .25,
    '2330.TW': .20,
    'nasdaq_100': .10,
    'sox': .15,
}
LOOKBACK_YEARS = (1, 3, 5)
DRAWDOWN_TOLERANCE = 1e-12  # 1 - 0.9 is 0.0999...98 in floating point
HOLDING_SESSIONS = (10, 20, 30)


@dataclass(frozen=True)
class RiskRule:
    single_drop: float
    multi_drop: float
    declining_count: int
    weighted_drop: float


def risk_level(returns, rules, weights=None):
    """Each rule corresponds to one ascending level and supports three trigger paths."""
    weights = BENCHMARK_WEIGHTS if weights is None else weights
    if set(weights) != set(BENCHMARK_WEIGHTS) or not all(
        isfinite(value) and value >= 0 for value in weights.values()
    ) or sum(weights.values()) <= 0:
        raise ValueError('invalid benchmark weights')
    if len(rules) != 4 or any(
        not 1 <= rule.declining_count <= len(weights)
        or any(not isfinite(value) or value <= 0 for value in
               (rule.single_drop, rule.multi_drop, rule.weighted_drop))
        for rule in rules
    ):
        raise ValueError('four valid risk rules are required')
    if any(key not in returns or not isfinite(returns[key]) for key in weights):
        return None
    weighted = sum(returns[key] * weight for key, weight in weights.items()) / sum(weights.values())
    return max((level for level, rule in enumerate(rules, start=1) if
                min(returns[key] for key in weights) <= -rule.single_drop
                or sum(returns[key] <= -rule.multi_drop for key in weights) >= rule.declining_count
                or weighted <= -rule.weighted_drop), default=0)


def single_benchmark_levels(returns, rules):
    """Use only each level's single-benchmark threshold for its own return."""
    return {
        key: max((level for level, rule in enumerate(rules, 1)
                  if value <= -rule.single_drop), default=0)
        for key, value in returns.items()
    }


def align_released_returns(released, taiwan_opens):
    """Assign each release once, to the first verified Taiwan open strictly after release.

    Inputs use timezone-aware indexes. The Taiwan calendar supplies actual opens.
    Multiple US closes during Taiwan holidays compound into one observable return.
    A Taiwan session without a fresh release remains missing.
    """
    if (released.index.tz is None or taiwan_opens.tz is None
            or not taiwan_opens.is_monotonic_increasing
            or not taiwan_opens.is_unique or not released.index.is_unique
            or released.index.hasnans or taiwan_opens.hasnans):
        raise ValueError('valid unique timezone-aware releases and Taiwan opens are required')
    if any(not isfinite(value) or value < -1 for value in released):
        raise ValueError('invalid released return')
    positions = taiwan_opens.searchsorted(released.index, side='right')
    covered = positions < len(taiwan_opens)
    # The first open has no preceding calendar boundary in this input.
    covered &= positions > 0
    groups = (1 + released[covered]).groupby(positions[covered]).prod() - 1
    result = pd.Series(index=taiwan_opens, dtype=float)
    result.iloc[groups.index.to_numpy(dtype=int)] = groups.to_numpy()
    return result


def downside_statistics(stock_returns, benchmark_returns, as_of, years, *, severe_drop, min_pairs=60):
    if years not in LOOKBACK_YEARS or not isfinite(severe_drop) or severe_drop <= 0:
        raise ValueError('invalid research window or severe-drop threshold')
    if not stock_returns.index.is_unique or not benchmark_returns.index.is_unique:
        raise ValueError('return timestamps must be unique')
    start = as_of - pd.DateOffset(years=years)
    paired = pd.concat([stock_returns.rename('stock'), benchmark_returns.rename('benchmark')], axis=1)
    paired = paired.loc[(paired.index > start) & (paired.index <= as_of)].dropna()
    paired = paired.loc[paired.apply(lambda column: column.map(isfinite)).all(axis=1)]
    down = paired.loc[paired.benchmark < 0]
    severe = down.loc[down.benchmark <= -severe_drop]
    result = {'pairs': len(paired), 'down_sessions': len(down), 'severe_sessions': len(severe)}
    if len(paired) < min_pairs:
        return {**result, 'status': 'insufficient_data'}
    variance = down.benchmark.var()
    return {
        **result,
        'status': 'available',
        'pearson': _finite_or_none(paired.stock.corr(paired.benchmark) if paired.stock.nunique()>1 and paired.benchmark.nunique()>1 else float('nan')),
        'spearman': _finite_or_none(paired.stock.rank().corr(paired.benchmark.rank()) if paired.stock.nunique()>1 and paired.benchmark.nunique()>1 else float('nan')),
        'up_probability': _finite_or_none((down.stock > 0).mean()),
        'down_market_mean': _finite_or_none(down.stock.mean()),
        'severe_market_mean': _finite_or_none(severe.stock.mean()),
        'downside_beta': _finite_or_none(down.stock.cov(down.benchmark) / variance) if variance > 0 else None,
    }


def _finite_or_none(value):
    return float(value) if isfinite(value) else None


@dataclass(frozen=True)
class BacktestRiskPolicy:
    """Research-only entry pause: after K net losing trades in a row, or once net equity is
    X below its peak, skip new entries for N sessions, then re-arm from the current equity.
    Holding, reducing and exiting are never affected."""
    max_consecutive_losses: int | None = None
    max_drawdown_pct: float | None = None
    cooldown_sessions: int = 20
    slippage_bps: int = 5

    def __post_init__(self):
        if self.max_consecutive_losses is None and self.max_drawdown_pct is None:
            raise ValueError('a risk policy needs at least one trigger')
        if self.max_consecutive_losses is not None and (
                type(self.max_consecutive_losses) is not int or self.max_consecutive_losses < 1):
            raise ValueError('max_consecutive_losses must be a positive integer')
        if self.max_drawdown_pct is not None and not (
                isinstance(self.max_drawdown_pct, (int, float)) and not isinstance(self.max_drawdown_pct, bool)
                and isfinite(self.max_drawdown_pct) and 0 < self.max_drawdown_pct < 1):
            raise ValueError('max_drawdown_pct must be between 0 and 1')
        if type(self.cooldown_sessions) is not int or self.cooldown_sessions < 1:
            raise ValueError('cooldown_sessions must be a positive integer')
        if type(self.slippage_bps) is not int or self.slippage_bps not in SLIPPAGE_BPS:
            raise ValueError('unsupported slippage')
        if self.max_drawdown_pct is not None:
            object.__setattr__(self, 'max_drawdown_pct', float(self.max_drawdown_pct))

    def describe(self):
        return {'max_consecutive_losses': self.max_consecutive_losses,
                'max_drawdown_pct': self.max_drawdown_pct,
                'cooldown_sessions': self.cooldown_sessions, 'slippage_bps': self.slippage_bps}


def backtest(adjusted_opens, signals, as_of, years, holding_sessions, *,
             allow_missing_opens=False, management=None, asset_type=None, policy=None,
             limit_states=None, delisted_at=None, final_price=None):
    """Enter at the next session open and avoid overlapping trades in one symbol.

    Signals are indexed by the time they became available and contain their
    historical risk level and benchmark (and optionally 'regime' labels). Series
    must be from verified sources. With asset_type, each trade also gets net
    returns after proportional fees, tax and 0/5/10 bps slippage per side. A
    policy (needs asset_type) pauses new entries in the simulation itself, so a
    signal skipped only because of an earlier trade can still be taken.

    limit_states (limit_fills.opening_states, one per session) adds fill rules: a buy fills only
    at an open known not to be limit-up, otherwise the signal is void; a sell waits, still
    holding, for the first open known not to be limit-down. Without it every open fills.

    A delisted stock's open positions would otherwise vanish from the results. With delisted_at
    (effective time, needs limit_states and asset_type) a position still held by then is closed
    there at final_price: an assumed value such as the last traded price, or almost 0 for the
    worst case, never a real fill.
    """
    if years not in LOOKBACK_YEARS or holding_sessions not in HOLDING_SESSIONS:
        raise ValueError('unsupported backtest window')
    if policy is not None and asset_type is None:
        raise ValueError('a risk policy needs an asset type for net returns')
    if (adjusted_opens.index.tz is None or not adjusted_opens.index.is_unique
            or not adjusted_opens.index.is_monotonic_increasing
            or any(not isfinite(price) or price <= 0 for price in
                   (adjusted_opens.dropna() if allow_missing_opens else adjusted_opens))):
        raise ValueError('verified adjusted session opens are required')
    prices = adjusted_opens.loc[adjusted_opens.index <= as_of]
    if limit_states is not None:
        limit_states = list(limit_states)
        if len(limit_states) != len(adjusted_opens) or not set(limit_states) <= STATES:
            raise ValueError('one limit state per session is required')

    if (delisted_at is None) != (final_price is None):
        raise ValueError('a delisting needs both its date and an assumed final price')
    if delisted_at is not None and (limit_states is None or asset_type is None
                                    or not isfinite(final_price) or final_price <= 0):
        raise ValueError('a delisting needs limit states, an asset type and a positive price')
    settled = delisted_at is not None and delisted_at <= as_of   # Not known before it happens.
    if settled:
        prices = prices.loc[prices.index < delisted_at]

    def sellable(position):
        """First session from `position` on whose open a sell can fill, or None by as_of."""
        return next((i for i in range(position, len(prices))
                     if limit_states[i] not in (DOWN, UNKNOWN) and not pd.isna(prices.iloc[i])), None)

    start = as_of - pd.DateOffset(years=years)
    trades = []
    last_exit = -1
    exits, reductions = [], []
    if management is not None:
        for stamp, action in sorted(management.items()):
            if stamp > as_of or action not in ('exit', 'reduce'):
                continue
            position = prices.index.searchsorted(stamp, side='right')
            if position < len(prices) and (limit_states is not None or not pd.isna(prices.iloc[position])):
                (exits if action == 'exit' else reductions).append(position)
    equity = peak = 1.0
    streak = triggers = blocked = paused = unpriced = 0
    blocked_until = -1
    limit_up_entries = unknown_entries = delayed_exits = delay_sessions = open_positions = delisted_exits = 0
    for available_at, signal in sorted(signals.items()):
        if not start <= available_at <= as_of or signal['action'] != 'buy':
            continue
        entry = prices.index.searchsorted(available_at, side='right')
        if entry <= last_exit or entry >= len(prices):
            continue
        if pd.isna(prices.iloc[entry]):
            unknown_entries += 1
            continue
        if entry <= blocked_until:
            blocked += 1
            continue
        if limit_states is not None and limit_states[entry] in (UP, UNKNOWN):
            limit_up_entries += limit_states[entry] == UP
            unknown_entries += limit_states[entry] == UNKNOWN
            continue
        exit_ = entry + holding_sessions
        exit_reason = 'time_limit'
        reduced = None
        if management is not None:
            early = bisect_right(exits, entry)
            if early < len(exits) and exits[early] < exit_:
                exit_ = exits[early]
                exit_reason = 'signal'
            reduction = bisect_right(reductions, entry)
            if reduction < len(reductions) and reductions[reduction] < exit_:
                reduced = reductions[reduction]
        if limit_states is not None and exit_ < len(prices):
            planned, exit_ = exit_, sellable(exit_)
            if exit_ is None and settled:
                exit_ = planned = len(prices)
            elif exit_ is None:   # Still unsold at as_of: no result, and no later entry either.
                last_exit = len(prices)
                open_positions += 1
                continue
            delayed_exits += exit_ > planned
            delay_sessions += exit_ - planned
            if reduced is not None and exit_ < len(prices):
                reduced = sellable(reduced)   # Not None: the exit itself is sellable.
                if reduced >= exit_:
                    reduced = None   # Both sells wait for the same open: one full exit.
        closed_out = settled and exit_ >= len(prices)
        if closed_out:   # len(prices) stands for the delisting itself, after the last session.
            exit_, exit_reason = len(prices), 'delisted'
            reduced = None if reduced is None else sellable(reduced)
            delisted_exits += 1
        elif exit_ >= len(prices) or pd.isna(prices.iloc[exit_]):
            # The position would still be held until its planned exit, so no other entry may
            # start before it; skipping the trade must not free earlier sessions (look-ahead).
            last_exit = exit_
            unpriced += 1
            open_positions += 1
            continue
        exit_price = final_price if closed_out else prices.iloc[exit_]
        legs = ((float(exit_price), 1.0),) if reduced is None else (
            (float(prices.iloc[reduced]), .5), (float(exit_price), .5))
        exit_price = sum(price * fraction for price, fraction in legs)
        trade = {
            'entry': prices.index[entry].isoformat(),
            'exit': (delisted_at if closed_out else prices.index[exit_]).isoformat(),
            'return': float(exit_price / prices.iloc[entry] - 1),
            'holding_sessions': int(exit_ - entry), 'level': signal['level'],
            'benchmark': signal['benchmark'],
        }
        for key in ('regime', 'regime_descriptive'):
            if key in signal:
                trade[key] = signal[key]
        if management is not None or closed_out:
            trade['exit_reason'] = exit_reason
            trade['reduction'] = prices.index[reduced].isoformat() if reduced is not None else None
        if asset_type is not None:
            exit_legs = tuple(ExitLeg(price, fraction) for price, fraction in legs)
            trade['net_return_by_slippage_bps'] = {
                str(bps): proportional_net_return(float(prices.iloc[entry]), exit_legs,
                                                  asset_type=asset_type, slippage_bps=bps)
                for bps in SLIPPAGE_BPS}
        trades.append(trade)
        last_exit = exit_
        if policy is not None:
            # The trade's result is known at its exit open, before any later entry.
            result = trade['net_return_by_slippage_bps'][str(policy.slippage_bps)]
            equity *= 1 + result
            peak = max(peak, equity)
            streak = streak + 1 if result < 0 else 0
            if ((policy.max_consecutive_losses is not None and streak >= policy.max_consecutive_losses)
                    or (policy.max_drawdown_pct is not None
                        and 1 - equity / peak >= policy.max_drawdown_pct - DRAWDOWN_TOLERANCE)):
                triggers += 1
                blocked_until = int(exit_) + policy.cooldown_sessions
                paused += int(max(0, min(blocked_until, len(prices) - 1) - exit_))
                streak, peak = 0, equity  # Re-arm: the same losses do not trigger again.
    result = {
        'trades': trades,
        'summary': _performance(trades),
        'levels': {level: _performance([trade for trade in trades if trade['level'] == level])
                   for level in range(5)},
        'benchmarks': {key: _performance([trade for trade in trades if trade['benchmark'] == key])
                       for key in (*BENCHMARK_WEIGHTS, 'combined')},
        'stats': summarize_returns([trade['return'] for trade in trades]),
        'unpriced_exits': unpriced,
        'limitations': ['報酬（return）未計入交易稅、手續費、滑價與流動性限制', '績效以單一標的依序成交計算'],
    }
    if asset_type is not None:
        result['net_summary_by_slippage_bps'] = {
            str(bps): summarize_returns([trade['net_return_by_slippage_bps'][str(bps)] for trade in trades])
            for bps in SLIPPAGE_BPS}
        result['cost_assumptions'] = cost_assumptions(asset_type)
        result['limitations'].append('淨報酬以比例手續費、證交稅與每邊 0/5/10 bps 滑價估算，'
                                     '未計最低手續費、跳檔與流動性')
        for key in ('regime', 'regime_descriptive'):
            if any(key in trade for trade in trades):
                result[key + 's'] = {name: _regime_group([t for t in trades if t.get(key, 'unknown') == name])
                                     for name in REGIMES}
    if limit_states is not None:
        result['limit_fills'] = {
            'limit_up_entries': limit_up_entries, 'unknown_entries': unknown_entries,
            'delayed_exits': int(delayed_exits), 'delay_sessions': int(delay_sessions),
            'open_positions': open_positions,
            **({'delisted_exits': delisted_exits} if delisted_at is not None else {})}
        result['limitations'].append(
            '開盤為漲停視為買不到（訊號作廢），開盤為跌停視為賣不掉（順延到可賣出的開盤）；'
            '開盤缺價或無法核對漲跌停的日子也不成交。截止日仍未賣出的部位不列入績效。'
            '未計委託量與盤中打開漲跌停的成交機會')
    if policy is not None:
        result['risk_policy'] = {**policy.describe(), 'triggers': triggers,
                                 'blocked_signals': blocked, 'paused_sessions': paused}
    return result


def _regime_group(trades):
    return {'count': len(trades),
            'gross': summarize_returns([t['return'] for t in trades]),
            'net_5bps': summarize_returns([t['net_return_by_slippage_bps']['5'] for t in trades])}


DEFAULT_RISK_POLICIES = {
    'consecutive_losses': BacktestRiskPolicy(max_consecutive_losses=3),
    'drawdown': BacktestRiskPolicy(max_drawdown_pct=.10),
    'both': BacktestRiskPolicy(max_consecutive_losses=3, max_drawdown_pct=.10),
}


def compare_risk_policies(adjusted_opens, signals, as_of, years, holding_sessions, *,
                          asset_type, allow_missing_opens=False, management=None, policies=None,
                          slippage_bps=5, limit_states=None):
    """Re-run the backtest under each research policy at one slippage; statistics only."""
    policies = DEFAULT_RISK_POLICIES if policies is None else policies
    policies = {name: replace(policy, slippage_bps=slippage_bps) for name, policy in policies.items()}
    args = dict(allow_missing_opens=allow_missing_opens, management=management, asset_type=asset_type,
                limit_states=limit_states)
    out = {}
    for name, policy in {'none': None, **policies}.items():
        trial = backtest(adjusted_opens, signals, as_of, years, holding_sessions, policy=policy, **args)
        out[name] = {'net': trial['net_summary_by_slippage_bps'][str(slippage_bps)],
                     'slippage_bps': slippage_bps,
                     **({'policy': trial['risk_policy']} if policy is not None else {})}
    return out


def _performance(trades):
    if not trades:
        return {'count': 0, 'win_rate': None, 'mean_return': None,
                'cumulative_return': None, 'mean_holding_sessions': None}
    returns = pd.Series([trade['return'] for trade in trades])
    return {
        'count': len(trades),
        'win_rate': float((returns > 0).mean()),
        'mean_return': float(returns.mean()),
        'cumulative_return': float((1 + returns).prod() - 1),
        'mean_holding_sessions': sum(trade['holding_sessions'] for trade in trades) / len(trades),
    }


def rank_candidates(candidates, thresholds, weights=None):
    """Rank verified, comparable 0–1 scores for the five benchmarks.

    Thresholds are ordered from strict to relaxed. Missing scores stay excluded
    in every tier. Technical and fundamental eligibility belongs to the caller.
    """
    weights = BENCHMARK_WEIGHTS if weights is None else weights
    if (set(weights) != set(BENCHMARK_WEIGHTS) or not all(
            isfinite(weight) and weight >= 0 for weight in weights.values())
            or sum(weights.values()) <= 0):
        raise ValueError('invalid benchmark weights')
    thresholds = tuple(thresholds)
    if (not thresholds or any(not isfinite(value) or not 0 <= value <= 1 for value in thresholds)
            or any(current < following for current, following in zip(thresholds, thresholds[1:]))):
        raise ValueError('provide thresholds in descending order')
    scores = {key: [] for key in ('combined', *BENCHMARK_WEIGHTS)}
    if len({candidate['symbol'] for candidate in candidates}) != len(candidates):
        raise ValueError('duplicate candidate symbols')
    denominator = sum(weights.values())
    for candidate in candidates:
        if candidate.get('eligible') is not True:
            continue
        row = candidate['scores']
        valid = {key: row[key] for key in BENCHMARK_WEIGHTS
                 if row.get(key) is not None and isfinite(row[key]) and 0 <= row[key] <= 1}
        for key, score in valid.items():
            scores[key].append({'symbol': candidate['symbol'], 'score': score})
        if len(valid) == len(weights):
            score = sum(valid[key] * weight for key, weight in weights.items()) / denominator
            scores['combined'].append({'symbol': candidate['symbol'], 'score': score})
    reports = {}
    for key, items in scores.items():
        ordered = sorted(items, key=lambda item: (-item['score'], item['symbol']))
        for tier, threshold in enumerate(thresholds):
            matches = [item for item in ordered if item['score'] >= threshold]
            if matches:
                break
        reports[key] = {'items': matches[:10], 'matched': len(matches),
                        'eligible': len(ordered), 'relaxation_tier': tier}
    return reports


def adjusted_stock_returns(history, sessions):
    """Build close-to-close returns, leaving gaps on both sides of a missing bar.

    Sessions come from the verified exchange calendar and must include one
    preceding session for the first requested return.
    """
    sessions = pd.DatetimeIndex(sessions)
    if not sessions.is_unique or not sessions.is_monotonic_increasing or sessions.hasnans:
        raise ValueError('valid ordered exchange sessions required')
    days = sessions.strftime('%Y-%m-%d')
    if not days.is_unique:
        raise ValueError('one session timestamp per trading day required')
    prices = pd.Series({row['date']: row['close'] for row in history['rows']}, dtype=float)
    prices = prices.reindex(days)
    prices.index = sessions
    return prices.pct_change(fill_method=None)


def align_us_index_history(history, us_closes, taiwan_opens, published_at):
    """Use verified US session closes and observation-specific publication times.

    Published timestamps are keyed by New York session date. Unstamped rows
    cannot produce a point-in-time return. They remain available for audits.
    """
    us_closes = pd.DatetimeIndex(us_closes)
    if (us_closes.tz is None or not us_closes.is_unique or us_closes.hasnans
            or not us_closes.is_monotonic_increasing):
        raise ValueError('verified ordered US closes required')
    days = us_closes.tz_convert('America/New_York').strftime('%Y-%m-%d')
    if not days.is_unique:
        raise ValueError('one US close per session required')
    prices = pd.Series({row['date']: row['close'] for row in history['rows']}, dtype=float)
    prices = prices.reindex(days)
    returns = prices.pct_change(fill_method=None)
    events = {}
    available = None
    for i, day in enumerate(days):
        current = published_at.get(day)
        previous = available
        available = None
        if current is None:
            continue
        available = pd.Timestamp(current)
        if pd.isna(available) or available.tz is None or available < us_closes[i]:
            raise ValueError('index publication precedes its US session close')
        if previous is not None and isfinite(returns.iloc[i]):
            released_at = max(previous, available)
            events[released_at] = (1 + events.get(released_at, 0)) * (1 + returns.iloc[i]) - 1
    released = pd.Series(list(events.values()), dtype=float,
                         index=pd.to_datetime(list(events), utc=True))
    return align_released_returns(released, taiwan_opens)
