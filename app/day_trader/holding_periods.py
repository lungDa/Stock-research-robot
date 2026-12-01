"""Offline fixed-horizon exit research; never submits orders."""
from datetime import timedelta
from decimal import Decimal

from app.day_trader.signals import analyze
from app.services.freshness import TAIPEI
from app.trading.fee_model import fee_breakdown

HORIZONS = (5, 15, 30, 60)


def compare_holding_periods(symbol, bars):
    """Compare identical signals with a complete 60-minute execution window.

    Independent hypothetical trades may overlap; totals are not portfolio returns.
    All horizons use the next bar open and the horizon's final bar close.
    """
    analyze(symbol, bars)
    for left, right in zip(bars, bars[1:]):
        if (right.timestamp - left.timestamp != timedelta(minutes=5)
                or right.timestamp.astimezone(TAIPEI).date()
                != left.timestamp.astimezone(TAIPEI).date()):
            raise ValueError('expected consecutive bars within one session')
    results = {str(h): [] for h in HORIZONS}
    incomplete = illiquid = 0
    for i in range(20, len(bars)):
        if analyze(symbol, bars[i-20:i+1])['signal'] != 'BREAKOUT_WATCH':
            continue
        window = bars[i+1:i+13]
        if len(window) != 12:
            incomplete += 1
            continue
        if any(bar.volume <= 0 for bar in window):
            illiquid += 1
            continue
        for h in HORIZONS:
            end = window[h//5-1]
            net = {}
            for bps in (0, 5, 10):
                stress = Decimal(bps) / 10000
                entry = Decimal(str(window[0].open)) * (1 + stress)
                exit_price = Decimal(str(end.close)) * (1 - stress)
                buy = fee_breakdown(entry, 1000, 'BUY', 'STOCK')
                sell = fee_breakdown(exit_price, 1000, 'SELL', 'STOCK')
                net[str(bps)] = str(buy['net_cash'] + sell['net_cash'])
            results[str(h)].append({'signal_end': bars[i].timestamp.isoformat(),
                                    'exit_end': end.timestamp.isoformat(),
                                    'net_twd': net})
    return {'tradable': False, 'shares': 1000, 'incomplete': incomplete,
            'illiquid': illiquid, 'horizons': results}
