import pytest

from app.trading.return_costs import ExitLeg, asset_type_for, proportional_net_return


def net(entry, legs, bps, kind='STOCK'):
    return proportional_net_return(entry, tuple(ExitLeg(p, f) for p, f in legs), asset_type=kind, slippage_bps=bps)


def test_flat_trade_still_pays_fees_and_tax():
    assert net(100., [(100., 1.)], 0) == pytest.approx(-0.005842, abs=1e-6)
    assert net(100., [(100., 1.)], 5) == pytest.approx(-0.006835, abs=1e-6)
    assert net(100., [(100., 1.)], 10) == pytest.approx(-0.007828, abs=1e-6)


def test_more_slippage_never_helps_and_etf_tax_is_lower():
    gross = 110. / 100 - 1
    values = [net(100., [(110., 1.)], b) for b in (0, 5, 10)]
    assert values[2] < values[1] < values[0] < gross
    assert net(100., [(110., 1.)], 5, 'ETF') > values[1]


def test_reduction_legs_match_a_single_exit_at_the_same_price():
    assert net(100., [(120., .5), (120., .5)], 5) == pytest.approx(net(100., [(120., 1.)], 5))
    split = net(100., [(130., .5), (110., .5)], 5)
    assert split == pytest.approx(net(100., [(120., 1.)], 5))


def test_rejects_bad_inputs():
    with pytest.raises(ValueError):
        net(100., [(100., .6)], 5)
    with pytest.raises(ValueError):
        net(100., [(100., 1.)], 3.5)
    with pytest.raises(ValueError):
        net(100., [(100., 1.)], 5, 'BOND')
    with pytest.raises(ValueError):
        net(0., [(100., 1.)], 5)


def test_asset_type_convention():
    assert asset_type_for('0050.TW') == 'ETF' and asset_type_for('2330.TW') == 'STOCK'
