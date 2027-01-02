"""Does FinMind TaiwanStockDividend carry ETF distributions with payment dates? One-off, by hand.

  FINMIND_TOKEN=... python -m scripts.probe_etf_dividends

8 requests (listed and OTC, monthly/quarterly/semiannual payers). Reads nothing from and writes
nothing to the database. Prints counts, dates and the 365-day per-unit total the existing
parser (app.providers.annual_free.taiwan_fund_profile) would produce; never the token.
"""
import json
import os
from datetime import date, timedelta

import requests

from app.providers.annual_free import FINMIND, taiwan_fund_profile, valid_day

ETFS = ('0050.TW', '0056.TW', '00878.TW', '00919.TW', '006208.TW',
        '00679B.TWO', '00937B.TWO', '00720B.TWO')


def probe(symbol, token, today):
    code = symbol.split('.')[0]
    reply = requests.get(FINMIND, params={'dataset': 'TaiwanStockDividend', 'data_id': code,
                                          'start_date': str(today - timedelta(days=400)), 'end_date': str(today)},
                         headers={'Authorization': 'Bearer ' + token}, timeout=(5, 20), allow_redirects=False)
    if reply.status_code != 200:
        return {'error': f'http_{reply.status_code}'}
    rows = reply.json().get('data')
    if not isinstance(rows, list):
        return {'error': 'no_data_field'}
    paid = sorted(str(valid_day(r.get('CashDividendPaymentDate'))) for r in rows
                  if valid_day(r.get('CashDividendPaymentDate')))
    ex = sorted(str(r.get('CashExDividendTradingDate')) for r in rows if r.get('CashExDividendTradingDate'))
    profile = taiwan_fund_profile(symbol, rows, today)
    return {'rows': len(rows), 'with_payment_date': len(paid), 'without_payment_date': len(rows) - len(paid),
            'first_payment': paid[0] if paid else None, 'last_payment': paid[-1] if paid else None,
            'last_ex_date': ex[-1] if ex else None,
            'paid_365d_per_unit': profile.get('cash_paid_365d_per_share'),
            'paid_365d_events': sum(str(today - timedelta(days=365)) < d <= str(today) for d in paid),
            'parser_accepts': bool(profile)}


def main():
    token = os.environ.get('FINMIND_TOKEN', '').strip()
    if not token:
        raise SystemExit('no token')
    today = date.today()
    out = {}
    for symbol in ETFS:
        try:
            out[symbol] = probe(symbol, token, today)
        except (requests.RequestException, ValueError, KeyError, AttributeError, TypeError) as error:
            out[symbol] = {'error': type(error).__name__}   # The message may carry the address.
    print('ETF_DIVIDEND_PROBE ' + json.dumps({'date': str(today), 'etfs': out}, ensure_ascii=False, sort_keys=True))


if __name__ == '__main__':
    main()
