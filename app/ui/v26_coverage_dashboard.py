"""Read-only V2.6.2 coverage dashboard.

Uses the existing authenticated quote API for an on-demand single stock.
No synthetic market totals and no client-side admin mutation.
"""
import pandas as pd
import streamlit as st

FIELDS = {
    'eps': 'EPS（五年）',
    'roe_pct': 'ROE（五年）',
    'fcf': '自由現金流（五年）',
    'revenue_cagr': '營收 CAGR',
    'cash_yield_pct': '現金殖利率（五年）',
    'cash_dividend_years': '現金配息紀錄（十年）',
}


def audit_scope(block):
    """Describe how much of the universe a snapshot audited; never call a sample the population."""
    audited = block.get('audited_symbols')
    universe = block.get('universe_symbols')
    if audited is None or universe is None:
        # Snapshot from before audited counts were recorded.
        return f"稽核 {block.get('stock_count')} 檔"
    if audited == 0:
        if block.get('stopped_early'):
            why = '資料庫查詢逾時' if block.get('stop_reason') == 'query_timeout' else '時間到'
            return f'未稽核（母體 {universe} 檔；{why}，下次接續）'
        return f'未稽核（母體 {universe} 檔）'
    text = f'本次稽核 {audited} / 母體 {universe} 檔'
    if block.get('stopped_early'):
        why = '資料庫查詢逾時' if block.get('stop_reason') == 'query_timeout' else '時間到'
        text += f'；{why}提前停止，下次接續，不是全市場數字'
    return text


def ratio_label(block):
    """Percentage, or why there is none; a zero denominator is never shown as 0%."""
    if block.get('audited_symbols') == 0:
        return '未稽核'
    if block.get('coverage_ratio') is None:
        return '無可計算資料'
    return f"{block['coverage_ratio'] * 100:.2f}%"


def render(api, personal, is_admin):
    st.subheader('📊 財務資料完整率')
    if not personal:
        st.info('請先完成 LINE 登入及個人密碼驗證，才能查看此頁面。')
        return

    st.caption('六項資料完整率為 Neon 初步診斷，未完成官方來源交叉驗證；不以示範數字冒充正式統計。')
    a, b, c = st.columns(3)
    a.metric('上市普通股完整率', '待連線')
    b.metric('上櫃普通股完整率', '待連線')
    c.metric('全市場回補進度', '待連線')
    summary = api('GET', '/coverage/summary')
    if summary:
        universe = summary.get('universe') or {}
        six = summary.get('six_factor_provisional') or {}
        if six.get('fresh') and six.get('coverage_ratio') is None:
            st.metric('六項指標初步資料覆蓋率（未驗證）', ratio_label(six))
            st.caption(audit_scope(six))
        elif six.get('fresh'):
            st.metric('六項指標初步資料覆蓋率（未驗證）', ratio_label(six))
            st.caption(f"已辨識 {six.get('known_items')} / {six.get('expected_items')} 個必要年度欄位；{audit_scope(six)}；非正式完整率。")
            gaps = six.get('missing_by_factor') or {}
            if gaps:
                st.dataframe(pd.DataFrame([{'指標': FIELDS.get(k, k), '缺漏年度欄位數': v} for k, v in gaps.items()]), hide_index=True, use_container_width=True)
        diagnostic = summary.get('three_field_diagnostic') or {}
        counts = universe.get('counts') or {}
        if universe.get('verified'):
            a.metric('上市普通股數量（已核對）', counts.get('TW', '待核對'))
            b.metric('上櫃普通股數量（已核對）', counts.get('TWO', '待核對'))
        if diagnostic.get('fresh') and diagnostic.get('coverage_ratio') is None:
            st.metric('三欄財報診斷覆蓋率（非六項完整率）', ratio_label(diagnostic))
            st.caption(audit_scope(diagnostic))
        elif diagnostic.get('fresh'):
            st.metric('三欄財報診斷覆蓋率（非六項完整率）', ratio_label(diagnostic))
            st.caption(f"已知欄位 {diagnostic.get('known_fields')} / {diagnostic.get('expected_fields')}；{audit_scope(diagnostic)}")
        rolling=summary.get('rolling_financial_coverage') or {}
        if rolling.get('fresh'):
            st.markdown('#### 滾動回補進度（未驗證）')
            st.metric('已抽查股票／當前母體', f"{rolling.get('audited_symbols', 0)} / {rolling.get('universe_symbols', 0)}")
            st.caption('累計最近7天逐檔診斷；未抽查的不算已知欄位，完整率只計算已抽查範圍。')
            listed=rolling.get('coverage_ratio_listed_years')
            if listed is not None:
                st.metric('上市後年度覆蓋率（目標 95%）', f"{listed*100:.2f}%")
                st.caption(f"不計公司上市（櫃）前的年度；只含有上市日期資料的 {rolling.get('listing_known_symbols', 0)} / "
                           f"{rolling.get('audited_symbols', 0)} 檔已抽查股票。含上市前年度的舊算法列在下表供參考。")
            market_rows=[]
            for market, data in (rolling.get('markets') or {}).items():
                ratio=data.get('coverage_ratio_audited')
                listed_m=data.get('coverage_ratio_listed_years')
                market_rows.append({'市場':'上市' if market=='TW' else '上櫃',
                    '股票母體':data.get('universe_symbols'),'已抽查':data.get('audited_symbols'),
                    '待抽查':data.get('unassessed_symbols'),
                    '上市後年度覆蓋率':f"{listed_m*100:.2f}%" if listed_m is not None else '待查',
                    '含上市前年度（舊算法）':f"{ratio*100:.2f}%" if ratio is not None else '待查'})
            if market_rows:st.dataframe(pd.DataFrame(market_rows),hide_index=True,use_container_width=True)
        st.info(summary.get('note', '六項完整率尚待核對。'))
    else:
        st.warning('Neon 統計 API 暫不可用；不顯示推估數字。')

    with st.form('v26_coverage_lookup'):
        symbol = st.text_input('個股代號（僅供既有資料查詢）', value='2330')
        lookup = st.form_submit_button('查看既有財報資料')
    if lookup:
        st.session_state.v26_coverage_symbol = symbol.strip().upper()
    target = st.session_state.get('v26_coverage_symbol')
    if target:
        coverage = api('GET', '/coverage/stock/' + target)
        if coverage and coverage.get('scope') == 'SIX_FACTOR_PERIOD_VERIFIED':
            st.markdown('#### 六項財報欄位完整率（Neon 初步檢查）')
            st.metric('已具備必要欄位與來源的項目', f"{coverage.get('complete_items', 0)} / {coverage.get('expected_items', 31)}")
            st.caption('此為暫定資料覆蓋率，尚未通過官方來源交叉驗證，不代表正式完整率。')
            missing = coverage.get('missing_years') or {}
            st.dataframe(pd.DataFrame([
                {'財務指標': FIELDS.get(field, field),
                 '缺漏年度': '、'.join(map(str, years)) if years else '無',
                 '狀態': '待補／待核對' if years else '欄位初步齊全'}
                for field, years in missing.items()
            ]), use_container_width=True, hide_index=True)
        # This endpoint is already protected by the application's session token.
        result = api('GET', '/quote/' + target)
        if result:
            if result.get('kind') != 'STOCK' or not str(result.get('symbol', '')).endswith(('.TW', '.TWO')):
                st.warning('此頁僅顯示台灣上市、上櫃個股；不將 ETF 或其他商品列入普通股完整率。')
            else:
                st.write('個股：', result.get('name', ''), '｜', result.get('symbol', target))
                annual = result.get('annual_rows') or {}
                rows = []
                for year, item in sorted(annual.items(), reverse=True):
                    if not isinstance(item, dict):
                        continue
                    rows.append({
                        '年度': year,
                        'EPS': item.get('eps'),
                        'ROE（%）': item.get('roe_pct'),
                        '營業現金流': item.get('operating_cash_flow'),
                        '資本支出': item.get('capital_expenditure'),
                        '現金股利支出總額': item.get('cash_dividends_paid'),
                        '營收': item.get('revenue'),
                        '現金殖利率（%）': item.get('cash_yield_pct'),
                    })
                if rows:
                    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
                    st.caption('此表為既有年度資料的原值預覽。尚未完成逐年度來源、口徑及期間核對，不據此宣稱六項指標已完整。空白不等於零。')
                else:
                    st.warning('目前沒有可顯示的年度財報資料，待後續資料回補。')
                quality = result.get('data_quality') or {}
                fields = quality.get('rule_fields') or []
                if fields:
                    st.markdown('#### 既有資料缺漏原因')
                    st.dataframe(pd.DataFrame([{
                        '項目': item.get('label'),
                        '狀態': item.get('state'),
                        '缺漏年度': '、'.join(map(str, item.get('missing_years') or [])),
                        '說明': item.get('reason'),
                    } for item in fields]), use_container_width=True, hide_index=True)

    st.divider()
    if is_admin:
        st.caption('管理員模式：手動回補功能尚未接入經後端授權的管理 API，暫不開放操作。')
    else:
        st.caption('一般使用者：僅供查看，不提供全市場回補操作。')
