"""Short LINE wording for a rule grade, naming what blocks a 資料不足 grade.

The grade itself is unchanged; this only tells the reader which rule items are
still being backfilled and which have no automatic source at all.
"""

SHORT = {'eps_latest': 'EPS', 'eps_avg': 'EPS', 'yield_avg': '殖利率', 'dividend_streak': '配息年數',
         'roe_avg': 'ROE', 'fcf_positive': '自由現金流', 'fcf_coverage': '自由現金流',
         'revenue_cagr': '營收成長', 'price_ma20': '還原均線', 'ma20_ma60': '還原均線',
         'etf_yield': 'ETF配息率', 'expense_pct': 'ETF費用率', 'volatility': '波動度'}
# data_quality states that more retries cannot fill.
NO_SOURCE = {'unsupported'}
NOT_CONFIGURED = {'not_configured'}
INSUFFICIENT = '資料不足'


def gap_note(row):
    """Return e.g. '待補 還原均線；無自動來源 ETF費用率', or None when not blocked."""
    rating = (row or {}).get('rating') or {}
    if rating.get('grade', INSUFFICIENT) != INSUFFICIENT:
        return None
    checks = rating.get('checks') or []
    if not checks:
        return '商品分類未確認' if rating.get('reason') == '商品分類不明' else None
    states = {f.get('metric'): f.get('state') for f in ((row.get('data_quality') or {}).get('rule_fields') or [])}
    pending, absent, unset = [], [], []
    for check in checks:
        if check.get('passed') is not None:
            continue
        metric = check.get('metric')
        name = SHORT.get(metric) or check.get('label') or str(metric)
        state = states.get(metric)
        target = absent if state in NO_SOURCE else unset if state in NOT_CONFIGURED else pending
        if name not in target:
            target.append(name)
    parts = []
    if rating.get('market_usable') is False:
        parts.append('行情未更新')
    if pending:
        parts.append('待補 ' + '、'.join(pending))
    if absent:
        parts.append('無自動來源 ' + '、'.join(absent))
    if unset:
        parts.append('未設定來源 ' + '、'.join(unset))
    return '；'.join(parts) or None


def grade_text(row):
    """Grade plus a short reason when the grade is 資料不足."""
    grade = ((row or {}).get('rating') or {}).get('grade', INSUFFICIENT)
    note = gap_note(row)
    return f'{grade}（{note}）' if note else grade
