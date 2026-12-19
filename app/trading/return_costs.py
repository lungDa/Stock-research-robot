"""Proportional trading costs for return-based research (no share counts).

Uses the fee and tax rates of app.trading.fee_model, without the minimum fee or
rounding to whole TWD: those need real share counts and would distort a return
series. Slippage is applied per side as a fraction of price (buy higher, sell
lower). Adjusted research prices are not exchange prices, so no tick rounding.
"""
from dataclasses import dataclass
from math import isfinite

from app.trading.fee_model import ETF_SELL_TAX, STANDARD_BROKER_RATE, STOCK_SELL_TAX

SLIPPAGE_BPS = (0, 5, 10)
FEE_RATE = float(STANDARD_BROKER_RATE)
SELL_TAX = {"STOCK": float(STOCK_SELL_TAX), "ETF": float(ETF_SELL_TAX)}


@dataclass(frozen=True)
class ExitLeg:
    price: float
    fraction: float


def asset_type_for(symbol):
    """The repository's Taiwan convention: ETF codes start with 00 (see paper.check_asset_type)."""
    return "ETF" if symbol.split(".")[0].startswith("00") else "STOCK"


def proportional_net_return(entry_price, exits, *, asset_type, slippage_bps, discount=1.0):
    """Net return of buying at entry_price and selling the exit legs, fees and tax included."""
    if asset_type not in SELL_TAX:
        raise ValueError("asset_type must be STOCK or ETF")
    if type(slippage_bps) is not int or not 0 <= slippage_bps <= 1000:
        raise ValueError("slippage_bps must be an integer from 0 to 1000")
    if not (isfinite(discount) and 0 < discount <= 1):
        raise ValueError("discount must be in (0, 1]")
    if not (isfinite(entry_price) and entry_price > 0) or not exits:
        raise ValueError("a positive entry price and at least one exit are required")
    if any(not (isfinite(leg.price) and leg.price > 0 and isfinite(leg.fraction) and leg.fraction > 0)
           for leg in exits) or abs(sum(leg.fraction for leg in exits) - 1) > 1e-9:
        raise ValueError("exit legs need positive prices and fractions summing to 1")
    slip = slippage_bps / 10000
    fee = FEE_RATE * discount
    cost = entry_price * (1 + slip) * (1 + fee)
    proceeds = sum(leg.fraction * leg.price * (1 - slip) * (1 - fee - SELL_TAX[asset_type]) for leg in exits)
    return proceeds / cost - 1


def assumptions(asset_type):
    return {
        "model": "proportional",
        "asset_type": asset_type,
        "asset_type_basis": "code_prefix_00_is_etf",
        "broker_fee_rate_per_side": FEE_RATE,
        "sell_tax_rate": SELL_TAX[asset_type],
        "slippage_bps_per_side": list(SLIPPAGE_BPS),
        "minimum_fee_modeled": False,
        "tick_rounding_modeled": False,
    }
