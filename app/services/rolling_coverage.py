"""Accumulate bounded financial observations without inventing missing fields."""
from collections import Counter

MAX_OBSERVATION_AGE = 7 * 86400
TARGET_RATIO = 0.95  # Read on listed years only (BOSS 2026-12-22); display, never a gate.


def accumulate(previous, symbols, observations, year, now, universe_verified, window=None):
    """Reconcile the current symbol set and observation age, never enable a gate.

    window ({factor: last fiscal year}) names the audited years; observations are kept while
    it is unchanged. Without it, the calendar year decides (the old behaviour), which
    discarded every observation on 1 January although the due years had not changed."""
    symbols=list(dict.fromkeys(symbols))
    allowed = set(symbols)
    entries = {}
    previous=previous if isinstance(previous,dict) else {}
    if window is None:
        same = previous.get('year') == year
    else:
        # A document written before windows were stored audited previous year - 1 for every factor.
        old = previous.get('window')
        if old is None and type(previous.get('year')) is int:
            old = {field: previous['year'] - 1 for field in window}
        same = old == window
    if same and previous.get('universe_verified') == universe_verified:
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
        unproven = Counter()
        split = 0
        by_year = {}
        year_split = 0
        pre_expected = pre_missing = listing_known = 0
        subset_known = subset_expected = 0
        for row in audited:
            gaps.update(row['missing_by_factor'])
            # Observations stored before the per-year field existed are left
            # out of the year breakdown (counted in year_split_symbols).
            pre = row.get('pre_listing')
            if (isinstance(pre, dict) and type(pre.get('expected')) is int
                    and type(pre.get('missing')) is int and 0 <= pre['missing'] <= pre['expected']):
                listing_known += 1
                pre_expected += pre['expected']
                pre_missing += pre['missing']
                subset_known += row['six_known']
                subset_expected += row['six_expected']
            years = row.get('missing_years')
            if isinstance(years, dict):
                year_split += 1
                for field, items in years.items():
                    bucket = by_year.setdefault(field, Counter())
                    bucket.update(str(y) for y in items if type(y) is int)
            # Observations from before this split was recorded carry no
            # breakdown: they count as unknown, not as zero.
            if isinstance(row.get('unproven_by_factor'), dict):
                unproven.update(row['unproven_by_factor'])
                split += 1
        known = sum(row['six_known'] for row in audited)
        expected = sum(row['six_expected'] for row in audited)
        counts[market] = {
            'universe_symbols': len(population), 'audited_symbols': len(audited),
            'unassessed_symbols': len(population)-len(audited),
            'known_items': known, 'expected_items_audited': expected,
            'coverage_ratio_audited': round(known/expected, 4) if expected else None,
            'missing_by_factor_audited': dict(gaps),
            # Subset of the missing counts: a stored number lacks provenance.
            'unproven_by_factor_audited': dict(unproven),
            'unproven_split_symbols': split,
            'missing_by_year_audited': {f: dict(sorted(c.items())) for f, c in sorted(by_year.items())},
            'year_split_symbols': year_split,
            # Items for years before first listing on this exchange (often no
            # public filing exists). BOSS (2026-12-22): the 95% target is read on
            # listed years only (coverage_ratio_listed_years); the full-denominator
            # ratio above stays for reference and no scheduling gate changes.
            # Computed only over observations that carry the listing split
            # (older observations without it are left out, not mixed in).
            'listing_known_symbols': listing_known,
            'listing_subset_known_items': subset_known,
            'listing_subset_expected_items': subset_expected,
            'coverage_ratio_listing_subset': round(subset_known/subset_expected, 4) if subset_expected else None,
            'pre_listing_expected_items': pre_expected,
            'pre_listing_missing_items': pre_missing,
            'pre_listing_known_items': pre_expected - pre_missing,
            'listed_years_known_items': subset_known - (pre_expected - pre_missing),
            'listed_years_expected_items': subset_expected - pre_expected,
            'coverage_ratio_listed_years': (round((subset_known - (pre_expected - pre_missing)) / (subset_expected - pre_expected), 4)
                                            if subset_expected - pre_expected > 0 else None),
        }
    known = sum(m['known_items'] for m in counts.values())
    expected = sum(m['expected_items_audited'] for m in counts.values())
    listed_known = sum(m['listed_years_known_items'] for m in counts.values())
    listed_expected = sum(m['listed_years_expected_items'] for m in counts.values())
    total = len(allowed)
    audited = len(entries)
    full = universe_verified and total > 0 and total == audited
    return {'year': year, **({'window': window} if window is not None else {}),
            'universe_verified': universe_verified, 'entries': entries,
            'summary': {'at': now, 'scope': 'ROLLING_SIX_FACTOR_PROVISIONAL',
                        'universe_verified': universe_verified, 'verified': False,
                        'universe_symbols': total, 'audited_symbols': audited,
                        'unassessed_symbols': total-audited, 'market_complete': full,
                        'known_items': known, 'expected_items_audited': expected,
                        'coverage_ratio_audited': round(known/expected,4) if expected else None,
                        'coverage_ratio_market': round(known/expected,4) if full and expected else None,
                        # The 95% target (BOSS 2026-12-22): listed years only, over the
                        # audited symbols whose observation carries the listing split.
                        'target_ratio': TARGET_RATIO, 'target_basis': 'listed_years',
                        'listed_years_known_items': listed_known,
                        'listed_years_expected_items': listed_expected,
                        'listing_known_symbols': sum(m['listing_known_symbols'] for m in counts.values()),
                        'coverage_ratio_listed_years': round(listed_known/listed_expected,4) if listed_expected > 0 else None,
                        'markets': counts,
                        'unproven_split_symbols': sum(m['unproven_split_symbols'] for m in counts.values()),
                        'observation_max_age_seconds': MAX_OBSERVATION_AGE,
                        'oldest_observation_at': min((r['at'] for r in entries.values()), default=None),
                        'note': '分批、未交叉核對的資料診斷；未抽查標的不當作零或完整；不可啟用95%切換。'}}
