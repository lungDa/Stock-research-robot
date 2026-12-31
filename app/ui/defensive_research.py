"""Streamlit view of the authenticated downside research report."""
import re

import streamlit as st

BENCHMARKS = {
    'tw_electronics': '電子工業類指數',
    'tw_semiconductors': '半導體類指數',
    '2330.TW': '台積電（2330）',
    'nasdaq_100': 'Nasdaq-100',
    'sox': '費城半導體指數',
}
REPORT_STATUS = {
    'calendar_missing': '缺少可核對的歷史交易日曆。',
    'stock_history_missing': '這檔股票尚無已驗證的還原日線。',
    'self_benchmark': '個股與基準相同，請選擇其他基準。',
}
BENCHMARK_STATUS = {
    'benchmark_history_missing': '缺少基準歷史行情',
    'publication_times_missing': '缺少逐日公布時間',
    'self_benchmark': '個股與基準相同，略過比較',
}
STATISTICS = (
    ('paired_coverage', '資料涵蓋率', '.1%'),
    ('pearson', 'Pearson', '.3f'),
    ('spearman', 'Spearman', '.3f'),
    ('up_probability', '逆勢上漲機率', '.1%'),
    ('down_market_mean', '逆勢平均報酬', '.2%'),
    ('severe_market_mean', '基準大跌時平均報酬', '.2%'),
    ('downside_beta', '下行 Beta', '.3f'),
)


def render(api, personal):
    if not personal:
        st.session_state.pop('defensive_report', None)
        st.info('請先登入個人功能，再查詢逆勢研究。')
        return

    with st.form('defensive_research'):
        symbol = st.text_input('台股代號', value='2330.TW', max_chars=12,
                               help='上市填 2330.TW，上櫃填 6488.TWO。')
        severe_drop = st.number_input('基準大跌門檻（%）', min_value=.1, max_value=100.,
                                       value=2., step=.1)
        submit = st.form_submit_button('查詢逆勢統計')
    if submit:
        st.session_state.pop('defensive_report', None)
        symbol = symbol.strip().upper()
        if not re.fullmatch(r'\d{4,6}[A-Z]?\.(TW|TWO)', symbol):
            st.error('請輸入含市場後綴的台股代號，例如 2330.TW 或 6488.TWO。')
            return
        with st.spinner('正在讀取已回補的行情與交易日曆…'):
            result = api('GET', '/defensive/research/' + symbol,
                         params={'severe_drop': severe_drop / 100})
        if result is not None:
            st.session_state['defensive_report'] = result

    saved = st.session_state.get('defensive_report')
    if saved is None:
        return
    result = saved
    if result['state'] != 'evaluated':
        st.warning(REPORT_STATUS.get(result['state'], '目前無法產生逆勢報告。'))
        return

    years = st.selectbox('統計期間', (1, 3, 5), format_func=lambda value: f'近 {value} 年')
    st.subheader(f"{result['symbol']} · 近 {years} 年")
    st.caption(f"統計截止 {result['as_of']}｜已回補日線截至 {result.get('stock_as_of') or '未提供'}"
               f"｜大跌門檻 {result['severe_drop']:.1%}｜每個基準至少 {result['min_pairs']} 組配對")
    rows = []
    for key, label in BENCHMARKS.items():
        benchmark = result['benchmarks'].get(key, {})
        stats = benchmark.get('periods', {}).get(str(years), {})
        state = BENCHMARK_STATUS.get(benchmark.get('state'), '資料未提供')
        if stats:
            state = '可計算' if stats['status'] == 'available' else '配對樣本不足'
        row = {'基準': label, '狀態': state,
               '配對／交易日': f"{stats['pairs']}／{stats['expected_sessions']}" if stats else '—',
               '下跌／大跌日': f"{stats['down_sessions']}／{stats['severe_sessions']}" if stats else '—'}
        for field, name, fmt in STATISTICS:
            value = stats.get(field)
            row[name] = format(value, fmt) if value is not None else '—'
        rows.append(row)
    st.dataframe(rows, hide_index=True)
    st.caption('台股基準使用同日收盤，供描述統計。美股基準依公布時間對齊下一個台灣開盤。')


def render_market_ranking(api, personal):
    if not personal:
        st.session_state.pop('defensive_market_snapshot', None)
        st.info('請先登入個人功能，再查看全市場逆勢排名。')
        return

    if st.button('讀取最新排名', key='load_defensive_market'):
        result = api('GET', '/defensive/market-ranking')
        if result is not None:
            st.session_state['defensive_market_snapshot'] = result
        elif st.session_state.get('defensive_market_snapshot'):
            st.warning('未能讀取最新排名，下方顯示上一次成功讀取的快照。')

    snapshot = st.session_state.get('defensive_market_snapshot')
    if snapshot is None:
        return
    if snapshot.get('state') != 'evaluated':
        st.info('目前沒有可讀取的全市場排名快照。')
        return

    coverage = snapshot['coverage']
    st.caption(f"收盤日 {snapshot['as_of']}｜產出時間 {snapshot['generated_at']}"
               f"｜具當日還原行情 {coverage['current_history']}／{coverage['universe']} 檔")
    period, group = st.columns(2)
    with period:
        years = st.selectbox('排名期間', (1, 3, 5), key='defensive_market_period',
                             format_func=lambda value: f'近 {value} 年')
    labels = {'combined': '五基準綜合榜', **BENCHMARKS}
    with group:
        key = st.selectbox('排名基準', tuple(labels), key='defensive_market_benchmark',
                           format_func=labels.__getitem__)

    periods = snapshot['periods']
    if 'screened_periods' in snapshot:
        use_screen = st.toggle('套用基本面與技術篩選', value=True, key='defensive_market_screen')
        counts = snapshot['screen_counts']
        st.caption(f"篩選通過 {counts['passed']} 檔｜未達規則 {counts['failed_rules']} 檔"
                   f"｜必要資料不足 {counts['missing_data']} 檔")
        if use_screen:
            periods = snapshot['screened_periods']
    ranking = periods[str(years)][key]
    if key == 'combined':
        unavailable = [label for code, label in BENCHMARKS.items()
                       if snapshot['benchmark_status'].get(code, {}).get('state') != 'evaluated']
        if unavailable:
            st.info('綜合榜仍缺少可用基準：' + '、'.join(unavailable))
            return
    else:
        state = snapshot['benchmark_status'].get(key, {}).get('state')
        if state != 'evaluated':
            st.info(BENCHMARK_STATUS.get(state, '基準資料未提供'))
            return

    threshold = snapshot['thresholds'][ranking['relaxation_tier']]
    st.caption(f"命中率門檻 {threshold:.0%}｜可評估 {ranking['eligible']} 檔｜符合 {ranking['matched']} 檔"
               f"｜至少 {snapshot['min_pairs']} 組配對及 {snapshot['min_down_sessions']} 個基準下跌日")
    if not ranking['items']:
        st.info('目前沒有個股具備足夠樣本。' if not ranking['eligible']
                else '目前沒有個股符合此榜單門檻。')
        return
    score_label = '加權逆勢命中率' if key == 'combined' else '逆勢上漲命中率'
    st.dataframe([
        {'名次': index, '股票代號': item['symbol'], score_label: format(item['score'], '.1%')}
        for index, item in enumerate(ranking['items'], start=1)
    ], hide_index=True)
    st.caption('命中率依歷史下跌日統計。綜合榜以五個基準的命中率加權計算。')


def render_line_preferences(api, personal):
    if not personal:
        st.session_state.pop('defensive_line_preference', None)
        st.session_state.pop('defensive_risk', None)
        st.info('請先登入個人功能，再設定 LINE 通知。')
        return
    if st.button('讀取 LINE 通知設定', key='load_defensive_line_preference'):
        st.session_state['defensive_line_preference'] = api('GET', '/defensive/line-preference')
        st.session_state['defensive_risk'] = api('GET', '/defensive/risk')
    risk = st.session_state.get('defensive_risk')
    if risk and risk.get('verified'):
        st.caption(f"最近一次已驗證的收盤風險 Level {risk['level']}｜交易日 {risk['session_date']}")
    elif risk:
        st.info('目前沒有已驗證的收盤風險資料。')
    check = (risk or {}).get('latest_check')
    if check:
        st.caption('最近檢查時間 ' + check['checked_at'])
        missing = check.get('missing', {})
        if missing:
            st.warning('本次資料不足：' + '、'.join(
                f"{BENCHMARKS.get(key, key)}（{BENCHMARK_STATUS.get(state, '缺少當期報酬')}）"
                for key, state in missing.items()
            ))
        elif check['state'] == 'calendar_missing':
            st.warning('本次缺少可核對的交易日曆。')
        elif check['state'] == 'close_timestamp_unverified':
            st.warning('本次無法核對台股收盤觀測時間。')
    refresh = (risk or {}).get('input_refresh')
    if refresh:
        st.caption('回補開始時間 ' + refresh['started_at'])
        labels = {
            'updated': '已更新', 'cached': '使用快取', 'partial': '部分完成',
            'finished': '已完成', 'failed': '更新失敗', 'cooldown': '等待重試',
            'not_configured': '尚未設定來源', 'awaiting_latest_session': '等待最新收盤',
            'calendar_missing': '缺交易日曆', 'calendar_failed': '日曆更新失敗',
            'calendar_updated': '已補交易日曆', 'busy': '更新工作執行中', 'budget': '等待可用額度',
        }
        rows = []
        for key, item in refresh['sources'].get('us_indices', {}).get('indices', {}).items():
            rows.append({'來源': BENCHMARKS.get(key, key),
                         '狀態': labels.get(item.get('freshness', item['state']), '待確認'),
                         '最新收盤': item.get('latest') or '—',
                         '應有收盤': item.get('expected_session') or '—'})
        for key, label in (('tw_indices', '證交所類股指數'), ('tsmc_adjusted', '台積電還原日線')):
            item = refresh['sources'].get(key, {})
            status = item.get('symbols', {}).get('2330.TW', item)
            rows.append({'來源': label, '狀態': labels.get(status.get('state'), '待確認'),
                         '最新收盤': item.get('as_of') or '—', '應有收盤': '—'})
        if not refresh['sources'].get('us_indices', {}).get('indices'):
            state = refresh['sources'].get('us_indices', {}).get('state')
            rows.insert(0, {'來源': 'FRED 美股指數', '狀態': labels.get(state, '待確認'),
                            '最新收盤': '—', '應有收盤': '—'})
        st.dataframe(rows, hide_index=True)
    saved = st.session_state.get('defensive_line_preference')
    if saved is None:
        return
    st.write('目前已開啟' if saved['enabled'] else '目前已關閉')
    label = '關閉逆勢通知' if saved['enabled'] else '開啟逆勢通知'
    if st.button(label, key='save_defensive_line_preference'):
        result = api('PUT', '/defensive/line-preference', json={'enabled': not saved['enabled']})
        if result is not None:
            st.session_state['defensive_line_preference'] = result
            st.rerun()


def render_swing(api, personal):
    if not personal:
        st.session_state.pop('defensive_swing_report', None)
        st.info('請先登入個人功能，再查看波段訊號與回測。')
        return
    labels = {'combined': '五基準綜合風險', **BENCHMARKS}
    with st.form('defensive_swing'):
        symbol = st.text_input('台股代號', value='2330.TW', max_chars=12, key='defensive_swing_symbol')
        benchmark = st.selectbox('回測基準', tuple(labels), format_func=labels.__getitem__)
        holding = st.checkbox('目前持有這檔股票')
        submit = st.form_submit_button('查詢波段訊號與回測')
    if submit:
        st.session_state.pop('defensive_swing_report', None)
        symbol = symbol.strip().upper()
        if not re.fullmatch(r'\d{4,6}[A-Z]?\.(TW|TWO)', symbol):
            st.error('請輸入含市場後綴的台股代號，例如 2330.TW 或 6488.TWO。')
            return
        with st.spinner('正在讀取行情與已驗證風險紀錄…'):
            result = api('GET', '/defensive/swing/' + symbol, params={'holding': str(holding).lower(), 'benchmark': benchmark})
        if result is not None:
            st.session_state['defensive_swing_report'] = result, holding
    saved = st.session_state.get('defensive_swing_report')
    if saved is None:
        return
    result, holding = saved
    if result['state'] != 'evaluated':
        st.warning(REPORT_STATUS.get(result['state'], '目前無法產生波段報告。'))
        return
    st.subheader(f"{result['symbol']} · {result['label']}")
    risk = result['risk_level']
    benchmark_label = labels.get(result.get('benchmark', 'combined'), '未提供')
    st.caption(f"{benchmark_label}｜訊號日期 {result['as_of']}｜{'持有中' if holding else '未持有'}"
               f"｜風險 {'缺資料' if risk is None else f'Level {risk}'}"
               f"｜已驗證風險 {result['verified_risk_sessions']} 日｜進場訊號 {result['entry_signals']} 次")
    st.info('回測範圍：只有目前仍在上市櫃的股票。已下市的股票查不到，所以整體績效可能偏高。')
    years = st.selectbox('回測期間', (1, 3, 5), key='defensive_swing_years',
                         format_func=lambda value: f'近 {value} 年')
    managed = ('managed_backtests' in result and st.toggle(
        '套用減碼與提早退場', key='defensive_swing_managed', help='首次減碼賣出原持倉 50%。'))
    comparisons = result['managed_backtests' if managed else 'backtests'][str(years)]
    slippage = st.selectbox('滑價假設（每邊）', (0, 5, 10), index=1, key='defensive_swing_slippage',
                            format_func=lambda value: f'{value} bps')
    rows = []
    for days, trial in comparisons.items():
        metrics = trial['summary']
        period_label = '最長持有期' if managed else '固定持有期'
        row = {period_label: int(days), '交易次數': metrics['count']}
        for key, label, fmt in (('win_rate', '勝率', '.1%'), ('mean_return', '平均報酬', '.2%'),
                                ('cumulative_return', '累積報酬', '.2%'),
                                ('mean_holding_sessions', '平均持有日數', '.1f')):
            value = metrics[key]
            row[label] = format(value, fmt) if value is not None else '—'
        net = trial.get('net_summary_by_slippage_bps', {}).get(str(slippage))
        if net is not None:
            for key, label, fmt in (('expectancy', '淨期望值', '.2%'), ('cumulative_return', '淨累積報酬', '.2%'),
                                    ('max_drawdown', '逐筆最大回撤', '.1%'), ('profit_factor', '獲利因子', '.2f'),
                                    ('max_consecutive_losses', '最長連虧', 'd')):
                value = net[key]
                row[label] = format(value, fmt) if value is not None else '—'
        fills = trial.get('limit_fills')
        if fills is not None:
            before = trial['without_limit_rules']['net_summary_by_slippage_bps'][str(slippage)]['cumulative_return']
            row['不計漲跌停的淨累積報酬'] = format(before, '.2%') if before is not None else '—'
            row['漲停買不到'] = fills['limit_up_entries']
            row['順延賣出'] = fills['delayed_exits']
            row['無法核對而未買'] = fills['unknown_entries']
            row['截止仍未賣出'] = fills['open_positions']
        rows.append(row)
    st.dataframe(rows, hide_index=True)
    if any('net_summary_by_slippage_bps' in trial for trial in comparisons.values()):
        st.caption(f'淨值欄位已扣手續費、證交稅與每邊 {slippage} bps 滑價（比例估算）；'
                   '逐筆最大回撤以每筆出場後的累積淨值計算，不含持有期間的浮動虧損。')
    policy_table = result.get('risk_policy_comparison', {}).get('managed' if managed else 'fixed', {}).get(str(years))
    if policy_table:
        with st.expander('風控規則對照（研究用，不影響實單；固定每邊 5 bps）'):
            names = {'none': '不設風控', 'consecutive_losses': '連虧 3 筆暫停 20 日',
                     'drawdown': '回撤 10% 暫停 20 日', 'both': '兩者皆用'}
            st.dataframe([
                {'持有期': int(days), '規則': names.get(name, name), '交易次數': item['net']['trades'],
                 '淨累積報酬': format(item['net']['cumulative_return'], '.2%')
                 if item['net']['cumulative_return'] is not None else '—',
                 '逐筆最大回撤': format(item['net']['max_drawdown'], '.1%')
                 if item['net']['max_drawdown'] is not None else '—',
                 '觸發次數': item.get('policy', {}).get('triggers', 0),
                 '略過訊號': item.get('policy', {}).get('blocked_signals', 0)}
                for days, by_rule in policy_table.items() for name, item in by_rule.items()
            ], hide_index=True)
    with st.expander('進出場紀錄與回測限制'):
        days = st.selectbox('查看持有期', tuple(comparisons), key='defensive_swing_duration',
                            format_func=lambda value: f'{value} 個交易日')
        trial = comparisons[days]
        if trial['trades']:
            st.dataframe([
                {'進場': item['entry'], '退場': item['exit'],
                 '報酬': format(item['return'], '.2%'), '進場時風險': item['level'],
                 **({'減碼': item['reduction'] or '—',
                     '退場原因': '退場訊號' if item['exit_reason'] == 'signal' else '持有期到期'}
                    if managed else {})}
                for item in trial['trades']
            ], hide_index=True)
        else:
            st.info('選定期間沒有已完成的模擬交易。')
        by_level = trial.get('levels', {})
        if any(metrics['count'] for metrics in by_level.values()):
            st.dataframe([
                {'進場時風險': f'Level {level}', '交易次數': metrics['count'],
                 '勝率': format(metrics['win_rate'], '.1%') if metrics['win_rate'] is not None else '—',
                 '平均報酬': format(metrics['mean_return'], '.2%') if metrics['mean_return'] is not None else '—'}
                for level, metrics in by_level.items()
            ], hide_index=True)
        regime_names = {'bull': '多頭', 'bear': '空頭', 'sideways': '盤整', 'unknown': '未知'}
        for key, title in (('regimes', '電子類指數趨勢（嚴格：只用當時已觀測資料）'),
                           ('regime_descriptives', '電子類指數趨勢（描述性：用現有完整歷史）')):
            groups = trial.get(key)
            if groups and any(group['count'] for group in groups.values()):
                st.caption(title)
                st.dataframe([
                    {'趨勢': regime_names[name], '交易次數': group['count'],
                     '勝率': format(group['net_5bps']['win_rate'], '.1%')
                     if group['net_5bps']['win_rate'] is not None else '—',
                     '淨期望值（5 bps）': format(group['net_5bps']['expectancy'], '.2%')
                     if group['net_5bps']['expectancy'] is not None else '—'}
                    for name, group in groups.items()
                ], hide_index=True)
        for limitation in [*result['limitations'], *trial['limitations']]:
            st.caption(limitation)
