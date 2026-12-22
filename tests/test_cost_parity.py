"""Item 22: every place that prices a trade uses the same fee and tax rules.

Rules (Taiwan, standard broker rate, no discount):
  commission 0.1425% per side, whole TWD, at least 20 TWD per order;
  sell tax 0.3% for stocks, 0.1% for ETFs; 0.15% for an eligible same-day stock day trade
  (the reduced rate runs to 2027-12-31). Odd lots pay the same rates and the same minimum.
Research models that leave out the minimum fee say so in their assumptions."""
from datetime import datetime
from decimal import Decimal

import pytest

from app.day_trader import tick_costs
from app.services.freshness import TAIPEI
from app.trading import fee_model, live_performance, return_costs


def test_rates_are_defined_once():
    assert fee_model.STANDARD_BROKER_RATE == Decimal('0.001425')
    assert fee_model.STOCK_SELL_TAX == Decimal('0.003') and fee_model.ETF_SELL_TAX == Decimal('0.001')
    assert return_costs.FEE_RATE == float(fee_model.STANDARD_BROKER_RATE)
    assert return_costs.SELL_TAX == {'STOCK': 0.003, 'ETF': 0.001}


@pytest.mark.parametrize('gross,side,kind,broker,tax', [
    (Decimal('2209000'), 'BUY', 'STOCK', Decimal('3148'), Decimal('0')),     # 2,350 shares at 940.
    (Decimal('2209000'), 'SELL', 'STOCK', Decimal('3148'), Decimal('6627')),
    (Decimal('9400'), 'BUY', 'STOCK', Decimal('20'), Decimal('0')),          # Odd lot: 13.4 -> minimum 20.
    (Decimal('9400'), 'SELL', 'STOCK', Decimal('20'), Decimal('28')),
    (Decimal('50'), 'BUY', 'STOCK', Decimal('20'), Decimal('0')),            # 1 share at 50 (real 12-17 test).
    (Decimal('100000'), 'SELL', 'ETF', Decimal('143'), Decimal('100')),      # 142.5 rounds half up.
])
def test_fee_model_examples(gross, side, kind, broker, tax):
    assert fee_model.fees_for_gross(gross, side, kind) == (broker, tax)


def test_live_performance_uses_the_same_fees_as_the_fee_model():
    for gross in (Decimal('50'), Decimal('9400'), Decimal('2209000')):
        for side in ('buy', 'sell'):
            assert live_performance.estimated_fees(gross, side, 'STOCK') == \
                fee_model.fees_for_gross(gross, side.upper(), 'STOCK')


def test_tick_cost_round_trip_matches_the_fee_model_and_reports_the_day_trade_tax_separately():
    when = datetime(2026, 12, 15, 10, 0, tzinfo=TAIPEI)
    row = tick_costs.round_trip_tick_costs('2330.TW', when, Decimal('940'), Decimal('950'), 10)['0']
    buy = fee_model.fee_breakdown(Decimal('940'), 10, 'BUY', 'STOCK')
    sell = fee_model.fee_breakdown(Decimal('950'), 10, 'SELL', 'STOCK')
    assert Decimal(row['commission_twd']) == buy['broker_fee'] + sell['broker_fee'] == 40   # Both at 20.
    assert Decimal(row['sell_tax_twd']) == sell['transaction_tax'] == Decimal('29')        # 28.5 -> 29.
    assert Decimal(row['net_twd']) == sell['net_cash'] + buy['net_cash'] == Decimal('31')
    # The 0.15% day-trade rate is shown beside the standard one, never silently used.
    assert Decimal(row['if_day_trade_eligible_sell_tax_twd']) == Decimal('14')              # 14.25 -> 14.
    assert Decimal(row['if_day_trade_eligible_net_twd']) == Decimal('46')


def test_no_day_trade_rate_after_it_expires():
    when = datetime(2028, 1, 3, 10, 0, tzinfo=TAIPEI)
    row = tick_costs.round_trip_tick_costs('2330.TW', when, Decimal('940'), Decimal('950'), 10)['0']
    assert 'if_day_trade_eligible_sell_tax_twd' not in row


def test_slippage_moves_both_sides_against_us_on_the_price_grid():
    when = datetime(2026, 12, 15, 10, 0, tzinfo=TAIPEI)
    rows = tick_costs.round_trip_tick_costs('2330.TW', when, Decimal('940'), Decimal('950'), 1000)
    assert [Decimal(rows[b]['buy_price']) for b in ('0', '5', '10')] == [Decimal('940'), Decimal('941'), Decimal('941')]
    assert [Decimal(rows[b]['sell_price']) for b in ('0', '5', '10')] == [Decimal('950'), Decimal('949'), Decimal('949')]
    # 4.7 and 9.4 TWD of slippage both round to one 1-TWD tick here, so 5 and 10 bps cost the same.
    assert Decimal(rows['10']['net_twd']) == Decimal(rows['5']['net_twd']) < Decimal(rows['0']['net_twd'])


def test_proportional_model_agrees_with_the_fee_model_when_the_minimum_does_not_bind():
    """Large order: the 20 TWD minimum never applies, so both models give the same return."""
    shares, entry, exit_ = 2000, Decimal('940'), Decimal('990')
    buy = fee_model.fee_breakdown(entry, shares, 'BUY', 'STOCK')
    sell = fee_model.fee_breakdown(exit_, shares, 'SELL', 'STOCK')
    exact = float((sell['net_cash'] / -buy['net_cash']) - 1)
    model = return_costs.proportional_net_return(940.0, [return_costs.ExitLeg(990.0, 1.0)],
                                                 asset_type='STOCK', slippage_bps=0)
    assert model == pytest.approx(exact, abs=2e-6)   # Whole-TWD rounding only.


def test_proportional_model_declares_it_leaves_out_the_minimum_fee():
    """For a one-share odd lot the minimum dominates; research results carry this label."""
    assert return_costs.assumptions('STOCK')['minimum_fee_modeled'] is False
    small = fee_model.fees_for_gross(Decimal('50'), 'BUY', 'STOCK')[0]
    assert small == 20 and float(small) / 50 > return_costs.FEE_RATE * 100
