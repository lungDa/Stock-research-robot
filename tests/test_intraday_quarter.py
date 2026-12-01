from scripts import check_intraday_quarter as quarter


def test_quarter_uses_only_shared_dates_including_no_signal_days(monkeypatch, tmp_path):
    def sample(archive, reference, month, symbol, *, daily):
        assert daily and reference.name == f'{symbol}-{month}.json'
        flat = {'trades': [], 'pending_next_bar': 0, 'shares': 1000}
        trade = {'entry_price': 25, 'gross_twd': '2', 'net_twd': '-1',
                 'net_twd_by_slippage_bps_per_side': {'5': '-2', '10': '-3'}}
        filled = {**flat, 'trades': [trade], 'pending_next_bar': 1}
        dates = {month+'-01': flat, month+'-02': filled}
        rejected = {}
        if symbol != '2002':
            dates[month+'-03'] = filled
        else:
            rejected[month+'-03'] = 'bad interval'
        return {'accepted_days': dates, 'rejected': rejected}
    monkeypatch.setattr(quarter, 'evaluate', sample)
    report = quarter.compare(tmp_path, 2024, 3)
    assert report['reference_sessions'] == 9 and len(report['common_dates']) == 6
    for stock in report['stocks'].values():
        assert stock['trades'] == stock['pending'] == 3
        assert stock['entry_twd'] == '75000' and stock['gross_twd'] == '6'
        assert stock['wins'] == 0 and stock['net_twd'] == {'0': '-3', '5': '-6', '10': '-9'}
