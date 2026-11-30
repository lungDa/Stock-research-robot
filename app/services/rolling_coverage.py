"""Accumulate bounded financial observations without inventing missing fields."""
from collections import Counter

MAX_OBSERVATION_AGE = 7 * 86400


def accumulate(previous, symbols, observations, year, now, universe_verified):
    """Reconcile the current symbol set and observation age, never enable a gate."""
    symbols=list(dict.fromkeys(symbols))
    allowed = set(symbols)
    entries = {}
    previous=previous if isinstance(previous,dict) else {}
    if previous.get('year') == year and previous.get('universe_verified') == universe_verified:
        for symbol, row in previous.get('entries', {}).items():
            if (symbol in allowed and isinstance(row, dict)
                    and type(row.get('at')) in (float, int)
                    and 0 <= now-row['at'] <= MAX_OBSERVATION_AGE):
                entries[symbol] = row
    for symbol, row in observations.items():
        if symbol not in allowed:
            continue
        old = entries.get(symbol, {})
        # Waiting age persists across successive rotating batches.
        waiting = old.get('waiting_since', now)
        if not isinstance(waiting, (int, float)) or not 0 <= now-waiting <= MAX_OBSERVATION_AGE*7:
            waiting = now
        entries[symbol] = {**row, 'at': now,
                           'waiting_since': waiting if row['six_known'] < row['six_expected'] else now}
    counts = {}
    for market in ('TW', 'TWO'):
        population = [s for s in symbols if s.endswith('.'+market)]
        audited = [entries[s] for s in population if s in entries]
        gaps = Counter()
        for row in audited:
            gaps.update(row['missing_by_factor'])
        known = sum(row['six_known'] for row in audited)
        expected = sum(row['six_expected'] for row in audited)
        counts[market] = {
            'universe_symbols': len(population), 'audited_symbols': len(audited),
            'unassessed_symbols': len(population)-len(audited),
            'known_items': known, 'expected_items_audited': expected,
            'coverage_ratio_audited': round(known/expected, 4) if expected else None,
            'missing_by_factor_audited': dict(gaps),
        }
    known = sum(m['known_items'] for m in counts.values())
    expected = sum(m['expected_items_audited'] for m in counts.values())
    total = len(allowed)
    audited = len(entries)
    full = universe_verified and total > 0 and total == audited
    return {'year': year, 'universe_verified': universe_verified, 'entries': entries,
            'summary': {'at': now, 'scope': 'ROLLING_SIX_FACTOR_PROVISIONAL',
                        'universe_verified': universe_verified, 'verified': False,
                        'universe_symbols': total, 'audited_symbols': audited,
                        'unassessed_symbols': total-audited, 'market_complete': full,
                        'known_items': known, 'expected_items_audited': expected,
                        'coverage_ratio_audited': round(known/expected,4) if expected else None,
                        'coverage_ratio_market': round(known/expected,4) if full and expected else None,
                        'markets': counts, 'observation_max_age_seconds': MAX_OBSERVATION_AGE,
                        'oldest_observation_at': min((r['at'] for r in entries.values()), default=None),
                        'note': '分批、未交叉核對的資料診斷；未抽查標的不當作零或完整；不可啟用95%切換。'}}
