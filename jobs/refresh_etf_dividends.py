"""ETF distributions with payment dates, kept as a shadow: nothing scores from it yet.

Why: jobs/refresh_annual drops every ETF (FinMind financial statements do not apply), so no
Taiwan ETF has a trailing 365-day paid yield. A probe on 2027-01-02 (run 53265979770) found
FinMind TaiwanStockDividend complete with payment dates for 8 listed and OTC ETFs.

Source: FinMind (not an official source). Each run:
1. ETF list from the exchanges: TWSE t187ap47_L (listed, no foreign-currency lines) and TPEx
   daily close quotes (codes 00xxx; C/K foreign-currency lines skipped). Weekly.
2. Official ex-dividend tables with an announced cash amount (TWSE TWT48U_ALL, TPEx
   tpex_exright_prepost and tpex_exright_daily) are kept as they appear: they only list the
   next few weeks, so they are accumulated (180 days) to check FinMind against.
3. Up to ETF_DIVIDENDS FinMind requests a day, oldest-fetched ETF first, and only while
   defensive-history's unused share and the foreground reserve stay free.
4. Audit: every accumulated official (code, ex-date) that a shadow covers is compared.
   Stage 2 (scoring reads the shadow) waits for a pass and its own PR.

Logs show counts and codes only.
"""
import json
import re
import time
from datetime import date, timedelta

import requests

from app.db import get, get_many, init_db, leased, put, put_many
from app.providers.annual_free import FINMIND, finite, taiwan_fund_profile, valid_day
from app.providers.bounded_http import fetch_json
from app.services.freshness import local_now

STATE = 'jobs:etf_dividends'
SHADOW = 'etf:dividends:shadow:'          # + symbol
OFFICIAL = 'etf:dividends:official'       # {'TW|00939|2027-01-04': {'cash': 0.15, 'seen': ts}}
AUDIT = 'etf:dividends:audit'
LISTED = 'https://openapi.twse.com.tw/v1/opendata/t187ap47_L'
OTC = 'https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes'
OFFICIAL_FEEDS = (('TW', 'https://openapi.twse.com.tw/v1/exchangeReport/TWT48U_ALL', 'Code', 'Date'),
                  ('TWO', 'https://www.tpex.org.tw/openapi/v1/tpex_exright_prepost', 'SecuritiesCompanyCode',
                   'ExRrightsExDividendDate'),
                  ('TWO', 'https://www.tpex.org.tw/openapi/v1/tpex_exright_daily', 'SecuritiesCompanyCode', 'Date'))
CODE = re.compile(r'00\d{2,3}[A-Z]?')
UNIVERSE_SECONDS = 7 * 86400
OFFICIAL_DAYS = 180
LOOKBACK_DAYS = 400
SECONDS = 240
TOLERANCE = 0.0005                        # Per-unit cash is published to 3-6 decimals.
MIN_UNIVERSE = 200
PASS_COMPARED = 9
PASS_SHARE = 0.95


def roc_day(text):
    """'1160104' -> '2027-01-04', or None."""
    text = str(text or '').strip()
    if not re.fullmatch(r'\d{7}', text):
        return None
    try:
        return str(date(int(text[:3]) + 1911, int(text[3:5]), int(text[5:])))
    except ValueError:
        return None


def universe_from(listed, otc):
    """Sorted ETF symbols from the two exchanges' own lists."""
    out = set()
    for row in listed:
        code = str(row.get('基金代號', '')).strip()
        if CODE.fullmatch(code) and '加掛外幣' not in str(row.get('基金類型', '')):
            out.add(code + '.TW')
    for row in otc:
        code = str(row.get('SecuritiesCompanyCode', '')).strip()
        if CODE.fullmatch(code) and code[-1] not in 'CK':
            out.add(code + '.TWO')
    return sorted(out)


def official_rows(suffix, rows, code_field, date_field, now):
    """{'suffix|code|ex-date': {'cash', 'seen'}} for rows with an announced cash amount."""
    out = {}
    for row in rows:
        code = str(row.get(code_field, '')).strip()
        day = roc_day(row.get(date_field))
        cash = finite(str(row.get('CashDividend', '')).strip() or None)
        if CODE.fullmatch(code) and day and cash is not None and cash > 0:
            out[f'{suffix}|{code}|{day}'] = {'cash': round(cash, 6), 'seen': now}
    return out


def merge_official(stored, fresh, today):
    """Accumulate; a changed amount keeps the newest; drop ex-dates older than OFFICIAL_DAYS."""
    cut = str(today - timedelta(days=OFFICIAL_DAYS))
    merged = {k: v for k, v in (stored or {}).items() if k.rsplit('|', 1)[1] >= cut}
    for key, value in fresh.items():
        old = merged.get(key)
        merged[key] = {**value, 'seen': old['seen']} if old and old.get('cash') == value['cash'] else value
    return merged


def compact(rows, code):
    """FinMind rows of one ETF -> [{'ex', 'pay', 'cash'}] (cash per unit, TWD)."""
    out = []
    for r in rows:
        if str(r.get('stock_id')) != code:
            continue
        a, b = finite(r.get('CashEarningsDistribution')), finite(r.get('CashStatutorySurplus'))
        ex = valid_day(r.get('CashExDividendTradingDate'))
        pay = valid_day(r.get('CashDividendPaymentDate'))
        out.append({'ex': str(ex) if ex else None, 'pay': str(pay) if pay else None,
                    'cash': None if a is None or b is None else round(a + b, 6)})
    return sorted(out, key=lambda x: (x['ex'] or '', x['pay'] or ''))


def audit(official, shadows):
    """Compare every official (code, ex-date) that a shadow fetched after it was announced covers."""
    compared, agree, disagree, absent, markets = 0, 0, [], [], set()
    for key, item in sorted(official.items()):
        suffix, code, ex = key.split('|')
        shadow = shadows.get(f'{code}.{suffix}')
        if not shadow or shadow.get('at', 0) < item['seen']:
            continue   # Not fetched since the exchange announced it: no verdict either way.
        cash = [r['cash'] for r in shadow.get('rows', []) if r.get('ex') == ex and r.get('cash') is not None]
        if not cash:
            absent.append(f'{code}.{suffix}')
            continue
        compared += 1
        markets.add(suffix)
        # Two different amounts for one ex-date is a conflict, even if one of them matches.
        if len(set(cash)) == 1 and abs(cash[0] - item['cash']) <= TOLERANCE:
            agree += 1
        else:
            disagree.append(f'{code}.{suffix}')
    # A distribution the exchange announced but FinMind lacks counts against the pass.
    checked = compared + len(absent)
    passed = compared >= PASS_COMPARED and markets == {'TW', 'TWO'} and agree >= PASS_SHARE * checked
    return {'verdict': 'pass' if passed else 'fail' if compared >= PASS_COMPARED else 'insufficient',
            'compared': compared, 'agree': agree, 'disagree': sorted(set(disagree)),
            'not_in_finmind': sorted(set(absent)), 'markets': sorted(markets)}


def room(used_finmind, used_defensive, used_etf, budget):
    """Requests this job may still make today without touching anyone else's share."""
    reserved = budget.FOREGROUND + max(0, budget.DEFENSIVE - used_defensive)
    return max(0, min(budget.ETF_DIVIDENDS - used_etf, budget.DAILY - reserved - used_finmind))


def fetch(symbol, token, today):
    code = symbol.split('.')[0]
    reply = requests.get(FINMIND, params={'dataset': 'TaiwanStockDividend', 'data_id': code,
                                          'start_date': str(today - timedelta(days=LOOKBACK_DAYS)),
                                          'end_date': str(today)},
                         headers={'Authorization': 'Bearer ' + token}, timeout=(5, 20), allow_redirects=False)
    if reply.status_code in (402, 403, 429):
        raise PermissionError(f'http_{reply.status_code}')
    reply.raise_for_status()
    rows = reply.json().get('data')
    if not isinstance(rows, list):
        raise ValueError('no_data_field')
    return rows


def _list(url, max_bytes):
    got = fetch_json(url, max_bytes=max_bytes, seconds=20, array=True, socket_timeout=(5, 15))
    if not got['complete']:
        raise ValueError('incomplete')
    return got['records']


def run(token, *, now=None, today=None, lists=None, finmind=None, budget=None, used=None, slot=None,
        clock=time.monotonic):
    """One pass. ``lists(url, max_bytes)``, ``finmind(symbol, token, today)``, ``used()`` and
    ``slot()`` are injectable for tests; production reads FinMind and the budget tables."""
    from app.services import finmind_budget
    now = time.time() if now is None else now
    today = today or local_now().date()
    lists = lists or _list
    finmind = finmind or fetch
    budget = budget or finmind_budget
    started = clock()
    result = {'fetched': 0, 'errors': {}, 'universe': 0}
    state = get(STATE, {}) or {}

    if not state.get('universe') or now - state.get('universe_at', 0) >= UNIVERSE_SECONDS:
        try:
            fresh = universe_from(lists(LISTED, 2 * 1048576), lists(OTC, 12 * 1048576))
            if len(fresh) >= MIN_UNIVERSE:
                state.update(universe=fresh, universe_at=now)
            else:
                result['errors']['universe'] = f'too_few:{len(fresh)}'
        except Exception as exc:   # Keep the last list.
            result['errors']['universe'] = type(exc).__name__
    symbols = state.get('universe') or []
    result['universe'] = len(symbols)

    fresh = {}
    for suffix, url, code_field, date_field in OFFICIAL_FEEDS:
        try:
            fresh.update(official_rows(suffix, lists(url, 2 * 1048576), code_field, date_field, now))
        except Exception as exc:
            result['errors'][url.rsplit('/', 1)[1]] = type(exc).__name__
    official = merge_official(get(OFFICIAL, {}), fresh, today)
    result['official'] = len(official)

    done = state.get('at', {})
    queue = sorted(symbols, key=lambda s: (done.get(s, 0), s))
    counts = used() if used else _used(today)
    left = room(*counts, budget)
    # The same protection again at every reservation, atomically, in case others spend meanwhile.
    ceiling = budget.DAILY - budget.FOREGROUND - max(0, budget.DEFENSIVE - counts[1])
    result['room'] = left
    writes = {}
    for symbol in queue:
        if left <= 0 or clock() - started > SECONDS:
            break
        if slot is not None and not slot():
            break
        if slot is None and not _slot(today, budget, ceiling):
            break
        left -= 1
        try:
            rows = compact(finmind(symbol, token, today), symbol.split('.')[0])
        except PermissionError as exc:
            result['errors']['finmind'] = str(exc)
            break
        except Exception as exc:
            result['errors'][symbol] = type(exc).__name__
            done[symbol] = now   # Try the others first next time.
            continue
        profile = taiwan_fund_profile(symbol, [{'stock_id': symbol.split('.')[0], 'CashDividendPaymentDate': r['pay'],
                                                'CashExDividendTradingDate': r['ex'], 'CashEarningsDistribution': r['cash'],
                                                'CashStatutorySurplus': 0, 'year': None} for r in rows if r['cash'] is not None],
                                      today)
        writes[SHADOW + symbol] = {'at': now, 'as_of': str(today), 'source': 'FinMind / TaiwanStockDividend',
                                   'official': False, 'rows': rows,
                                   'paid_365d_per_unit': profile.get('cash_paid_365d_per_share')}
        done[symbol] = now
        result['fetched'] += 1
    keep = set(symbols)
    state['at'] = {s: t for s, t in done.items() if s in keep} if symbols else done
    paid = {**state.get('paid', {}), **{k[len(SHADOW):]: v['paid_365d_per_unit'] is not None for k, v in writes.items()}}
    state['paid'] = {s: v for s, v in paid.items() if s in keep} if symbols else paid
    # Only the ETFs an official row names are read back for the audit (at most 80 per statement).
    named = sorted({f"{k.split('|')[1]}.{k.split('|')[0]}" for k in official} - {k[len(SHADOW):] for k in writes})
    shadows = {}
    for at in range(0, len(named), 80):
        got = get_many([SHADOW + s for s in named[at:at + 80]])
        shadows.update({k[len(SHADOW):]: v for k, v in got.items() if isinstance(v, dict)})
    shadows.update({k[len(SHADOW):]: v for k, v in writes.items()})
    result['shadows'] = len(state['paid'])   # Stored successfully, not merely attempted.
    result['with_paid_365d'] = sum(state['paid'].values())
    result['audit'] = audit(official, shadows)
    put_many({**writes, OFFICIAL: official, AUDIT: {'at': now, **result['audit']},
              STATE: {**state, 'last': {k: v for k, v in result.items() if k != 'audit'}, 'checked_at': now}})
    return result


def _used(today):
    from app.db import budget_used
    day = str(today)
    return (budget_used('finmind:' + day), budget_used('defensive_history:' + day),
            budget_used('etf_dividends:' + day))


def _slot(today, budget, ceiling):
    """This job's own share, then the shared day under the protected ceiling, then the hour."""
    from app.db import reserve_budget
    from app.services.data_queue import background_cap
    from app.services.finmind_budget import hourly_slot
    day = str(today)
    return (reserve_budget('etf_dividends:' + day, budget.ETF_DIVIDENDS)
            and reserve_budget('finmind:' + day, min(ceiling, background_cap('finmind', budget.DAILY)))
            and hourly_slot())


def main():
    import os
    token = os.environ.get('FINMIND_TOKEN', '').strip()
    if not token:
        print('ETF_DIVIDENDS ' + json.dumps({'status': 'no_token'}))
        return
    init_db()
    with leased('etf:dividends:worker', SECONDS + 60) as owned:
        result = run(token) if owned else {'status': 'busy'}
    print('ETF_DIVIDENDS ' + json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == '__main__':
    main()
