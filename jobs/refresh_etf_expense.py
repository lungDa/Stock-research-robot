"""每週最多一次：投信投顧公會全年費用比率 → 上市ETF年度總費用率。

只用官方免費來源：SITCA 全年各項費用比率（以基金統編識別）＋TWSE
t187ap47_L 基金基本資料（基金代號↔基金統一編號、成立日期）。年中才成立的
基金，全年合計只涵蓋部分月份，會低估費用率，所以只收目標年度開始前已成立者。
失敗時保留既有資料。
"""
import logging
import os
import re
import time
from collections import Counter
from datetime import date

import requests

from app.db import init_db, get, put
from app.providers.bounded_http import fetch_json
from app.providers.sitca_expense import BASIS, URL, ContractError, NotPublished, fetch_year
from app.providers.taiwan_official import trading_date
from app.services.freshness import local_now

KEY = 'etf:expense:TW'
STATE = 'jobs:etf_expense'
FUNDS = 'https://openapi.twse.com.tw/v1/opendata/t187ap47_L'
REFRESH_SECONDS = 7 * 86400
RETRY_SECONDS = 86400
BUDGET_SECONDS = 140   # Daily 步驟上限3分鐘；保留時間給安裝後初始化、資料庫與解析
SHRINK_LIMIT = 0.8      # 同年度對應檔數縮水超過兩成，視為來源異常並保留舊資料


def map_funds(records, sitca, year):
    """以統編對應上市ETF代號；只收目標年度1月1日前成立、代號唯一且統編只對應一檔原幣基金者。

    回傳 (rows, excluded)：excluded 為 {代號: 原因}，原因為 new_fund（年度開始後才成立）、
    not_in_sitca（公會未收錄，例如期貨信託ETF、已更名或下市）或 ambiguous（對應不唯一）。
    """
    start = date(year, 1, 1).isoformat()
    funds = []
    for row in records:
        code = str(row.get('基金代號', '')).strip()
        tax_id = str(row.get('基金統一編號', '')).strip()
        if not re.fullmatch(r'\d{4,6}[A-Z]?', code) or not re.fullmatch(r'\d{8}', tax_id):
            continue
        funds.append((code, tax_id, row.get('成立日期', ''), '加掛外幣' in str(row.get('基金類型', ''))))
    # 唯一性先於日期解析：日期無效的衝突列也要讓整組不採用。
    codes = Counter(code for code, _, _, _ in funds)
    # 加掛外幣級別與原幣級別是同一檔基金（同統編、同費用）；除此之外統編須唯一。
    primaries = Counter(tax for _, tax, _, foreign in funds if not foreign)
    taxes = Counter(tax for _, tax, _, _ in funds)
    rows, excluded = {}, {}
    for code, tax_id, raw_date, _ in funds:
        if codes[code] != 1 or not (taxes[tax_id] == 1 or primaries[tax_id] == 1):
            excluded[code] = 'ambiguous'
            continue
        try:
            established = trading_date(raw_date)
        except (ValueError, TypeError):
            excluded[code] = 'ambiguous'
            continue
        if established >= start:
            excluded[code] = 'new_fund'
        elif tax_id not in sitca:
            excluded[code] = 'not_in_sitca'
        else:
            item = sitca[tax_id]
            rows[code] = {'pct': item['pct'], 'tax_id': tax_id, 'sitca_name': item['name'],
                          'established': established, 'direct_pct': item.get('direct_pct'),
                          'accounting_pct': item.get('accounting_pct')}
    return rows, excluded


def _summary(result):
    path = os.getenv('GITHUB_STEP_SUMMARY')
    if not path:
        return
    lines = ['### ETF 年度總費用率（投信投顧公會）', '',
             f"- 狀態：{result.get('status')}", f"- 年度：{result.get('year')}"]
    if 'count' in result:
        lines.append(f"- 對應檔數：{result['count']}")
    if result.get('skipped'):
        lines.append('- 未採用：' + '、'.join(f'{k} {v}' for k, v in sorted(result['skipped'].items())))
    for error in result.get('errors', []):
        lines.append(('- 失敗：' if result.get('status') == 'failed' else '- 備註：') + error)
    with open(path, 'a', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')


def run(now=None):
    from app.db import leased
    init_db()
    with leased('etf:expense:worker', 300) as owned:
        if not owned:
            return {'status': 'busy'}
        result = _run(now)
        put(STATE, {**get(STATE, {}), **result, 'checked_at': time.time()})
        print(result)
        return result


def _run(now=None):
    now = time.time() if now is None else now
    started = time.monotonic()
    state = get(STATE, {})
    current = get(KEY, {})
    this_year = local_now().date().year
    if now < state.get('next_attempt', 0):
        return {'status': 'cached', 'year': current.get('year')}
    put(STATE, {**state, 'next_attempt': now + RETRY_SECONDS})
    sitca, year, errors = None, None, []
    # 1–2月公會可能尚未公布上一年度12月；退回前一年度。連線層失敗不再重試另一年度。
    for candidate in (this_year - 1, this_year - 2):
        if candidate < current.get('year', 0):
            break
        if candidate == current.get('year') and now - current.get('fetched_at', 0) < REFRESH_SECONDS:
            return {'status': 'cached', 'year': candidate, **({'errors': errors} if errors else {})}
        left = BUDGET_SECONDS - 20 - (time.monotonic() - started)
        if left < 10:
            errors.append(f'{candidate}:時間預算不足')
            break
        try:
            sitca, year = fetch_year(candidate, seconds=left), candidate
            break
        except NotPublished as exc:
            errors.append(f'{candidate}:{exc}')
        except ContractError as exc:
            # 格式變更不退回前一年度，避免以舊年度成功掩蓋來源異常。
            errors.append(f'{candidate}:{exc}')
            break
        except requests.RequestException as exc:
            errors.append(f'{candidate}:{type(exc).__name__}')
            break
    failed = {'status': 'failed', 'year': current.get('year')}
    if sitca is None:
        logging.warning('公會費用比率暫不可用，保留既有資料：%s', errors)
        return {**failed, 'errors': errors}
    left = BUDGET_SECONDS - (time.monotonic() - started)
    try:
        funds = fetch_json(FUNDS, max_bytes=1048576, seconds=max(1, min(15, left)), array=True, socket_timeout=(5, 10))
    except Exception as exc:
        logging.warning('上市基金基本資料暫不可用，保留既有資料')
        return {**failed, 'errors': ['t187ap47_L:' + type(exc).__name__]}
    if not funds['complete']:
        return {**failed, 'errors': ['t187ap47_L:回應未完整']}
    rows, excluded = map_funds(funds['records'], sitca, year)
    skipped = dict(Counter(excluded.values()))
    if len(rows) < 50:
        return {**failed, 'errors': [f'只對應到{len(rows)}檔，疑似格式變更'], 'skipped': skipped}
    previous = len(current.get('rows', {}))
    if current.get('year') == year and len(rows) < previous * SHRINK_LIMIT:
        return {**failed, 'errors': [f'對應檔數由{previous}降為{len(rows)}，疑似來源異常，保留既有資料'],
                'skipped': skipped}
    put(KEY, {'year': year, 'fetched_at': now, 'source_url': URL, 'basis': BASIS,
              'count': len(rows), 'skipped': skipped, 'excluded': excluded, 'rows': rows})
    put(STATE, {**get(STATE, {}), 'next_attempt': now + REFRESH_SECONDS})
    return {'status': 'ok', 'year': year, 'count': len(rows), 'skipped': skipped,
            **({'errors': errors} if errors else {})}


def main():
    outcome = run()
    _summary(outcome)
    # continue-on-error 讓掃描與推播照常進行；失敗仍要在 Actions 顯示紅字。
    if outcome.get('status') == 'failed':
        raise SystemExit(1)


if __name__ == '__main__':
    main()
