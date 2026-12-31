"""只透過 API 存取使用者資料；個人金鑰只保存在目前 session。"""
import os,requests,pandas as pd
import streamlit as st
from app.ui.browser_session import browser_session
from app.services.freshness import format_updated_at,quote_note
from app.services.multifactor import YIELD_BASIS_LABELS,yield_basis_of
st.set_page_config(page_title='股海燈塔',page_icon='🌊',layout='wide')
st.title('🌊 股海燈塔')
st.caption('台美股・ETF｜存股與波段規則篩選')
from app.release import VERSION
st.caption('網站版本 '+VERSION)
try: base=st.secrets.get('API_BASE_URL',os.getenv('API_BASE_URL','http://localhost:10000'))
except FileNotFoundError: base=os.getenv('API_BASE_URL','http://localhost:10000')
def api(method,path,**kwargs):
    st.session_state.api_last_status=None
    # 訪客只走公開GET端點；個人寫入端點仍由後端強制認證。
    if not st.session_state.get('personal_active') and method=='GET' and (path.startswith(('/quote/','/fundamentals/status/')) or path=='/scan'):
        path='/public'+path
    if not st.session_state.get('personal_active') and method=='POST' and path.startswith(('/fundamentals/prepare/','/fundamentals/request/')):
        path='/public'+path
    headers={'Authorization':'Bearer '+st.session_state.token} if st.session_state.get('token') else {}
    try:
        r=requests.request(method,base+path,headers=headers,timeout=45,**kwargs)
        st.session_state.api_last_status=r.status_code
        if r.status_code>=400:
            try: detail=r.json().get('detail','請稍後重試')
            except ValueError: detail='請稍後重試'
            st.error(str(detail));return None
        return r.json()
    except requests.Timeout:
        st.error('服務回應逾時，可能正在喚醒。請稍後再試；若剛才送出設定或模擬委託，請先讀取結果，勿更換委託識別碼重送。');return None
    except (requests.RequestException,ValueError):
        st.error('服務暫時無法連線或回應不完整，請稍後重試。');return None

# Maintenance gate before login, callbacks, public queries or any write controls.
try:
    maintenance_response=requests.get(base+'/maintenance/status',timeout=8)
    maintenance_response.raise_for_status()
    maintenance_active=bool(maintenance_response.json().get('maintenance',True))
except (requests.RequestException,ValueError,TypeError):
    st.warning('目前無法確認服務狀態，可能正在喚醒。請稍後按下重新連線；登入資料會保留。')
    if st.button('重新連線',key='retry_service'):st.rerun()
    st.stop()
if maintenance_active:
    st.warning('系統維護中，暫停登入、查詢與交易操作。請稍後再試。')
    st.stop()

# Browser restoration is non-blocking: public quotes and analysis remain available
# while the optional personal session is being recovered.
if st.session_state.get('browser_logout_pending'):
    cleared=browser_session(command='clear',key='browser_session_clear')
    if cleared is None:
        st.session_state.clear()
        st.rerun()
    st.info('正在清除登入狀態…')
    st.stop()

# Keep the browser bridge mounted in authenticated tabs too. Otherwise a
# newly opened tab cannot request the token from an already logged-in tab.
if not st.query_params.get('login_code'):
    restored=browser_session(command='read',key='browser_session_read')
    if not st.session_state.get('token') and isinstance(restored,dict) and restored.get('token'):
        st.session_state.token=restored['token']
        st.rerun()

if st.query_params.get('login_code'):
    code=st.query_params['login_code'];st.query_params.clear()
    result=api('POST','/auth/redeem',json={'code':code})
    if result:
        st.session_state.clear()
        st.session_state.token=result['token'];st.session_state.login_name=result.get('name','LINE使用者')
        st.session_state.browser_token_needs_sync=True
        st.rerun()

if st.session_state.get('token') and st.session_state.pop('browser_token_needs_sync',False):
    browser_session(command='set',token=st.session_state.token)

st.session_state.personal_active=False
if st.session_state.get('token'):
    info=api('GET','/auth/me')
    if info:
        st.session_state.login_stage=info['stage'];st.session_state.login_name=info['name']
        st.session_state.password_change_required=info['password_change_required']
        st.session_state.is_admin=info.get('is_admin',False)
        st.session_state.personal_active=info['stage']=='active'
    elif st.session_state.get('api_last_status')==401:
        st.session_state.browser_logout_pending=True
        st.rerun()
    else:
        st.warning('暫時無法確認登入狀態，已保留登入資料。恢復連線前暫停個人操作。')
        if st.button('重新確認登入',key='retry_login'):st.rerun()
        st.stop()

with st.sidebar:
    if not st.session_state.get('token'):
        st.subheader('個人功能登入')
        st.caption('行情與選股免登入。個人功能先用LINE綁定身分，再驗證個人密碼。')
        if st.button('使用 LINE 登入個人功能'):
            result=api('POST','/auth/line/start',json={})
            if result:st.session_state.authorize_url=result['authorize_url']
        if st.session_state.get('authorize_url'):
            st.link_button('前往 LINE 認證',st.session_state.authorize_url)
            st.caption('請在2分鐘內開啟；LINE會在新頁面完成登入並返回。')
    elif st.session_state.get('login_stage')=='password':
        st.write('LINE身分：'+st.session_state.get('login_name',''))
        if st.session_state.get('password_change_required'):st.info('舊帳戶請驗證原有密碼，再修改為8位數字。')
        with st.form('personal_password'):
            password=st.text_input('個人密碼',type='password',max_chars=8)
            verify=st.form_submit_button('驗證密碼')
        if verify:
            result=api('POST','/auth/password/verify',json={'password':password})
            if result:
                st.session_state.pop('result',None)
                st.rerun()
    elif st.session_state.get('login_stage')=='risk_otp':
        st.warning('偵測到此工作階段曾輸入錯誤密碼，最高管理員須完成 LINE 二次驗證。')
        if st.button('發送異常登入驗證碼',key='risk_otp_send'):
            if api('POST','/auth/risk/otp') is not None:st.success('驗證碼已發送，5 分鐘內有效。')
        with st.form('risk_otp_form'):
            risk_code=st.text_input('六位數 LINE 驗證碼',type='password',max_chars=6)
            risk_submit=st.form_submit_button('完成登入安全驗證')
        if risk_submit:
            if api('POST','/auth/risk/verify',json={'code':risk_code}) is not None:st.rerun()
    elif st.session_state.get('login_stage') in ('change_password','setup_password'):
        st.info('首次綁定完成，請先設定個人8位數字密碼。')
        with st.form('first_password_change'):
            new=st.text_input('新密碼（8位數字）',type='password',max_chars=8)
            confirm=st.text_input('再次輸入新密碼',type='password',max_chars=8)
            change=st.form_submit_button('設定密碼並開啟個人功能')
        if change:
            if new!=confirm:st.error('兩次新密碼不一致')
            elif api('POST','/auth/password/change',json={'new_password':new}):
                st.session_state.pop('result',None)
                st.rerun()
    else:
        st.write('已登入：'+st.session_state.get('login_name','LINE使用者'))
    if st.session_state.get('token') and st.button('登出'):
        if os.getenv('AGENT_MANAGER_UI_ENABLED')=='1' and st.session_state.get('is_admin') is True:
            try:
                api('POST','/admin/agents/clear')
            except Exception:
                pass
        for key in list(st.session_state):
            if key.startswith('agent_manager_'):st.session_state.pop(key,None)
        api('POST','/auth/logout');st.session_state.browser_logout_pending=True;st.rerun()
personal=bool(st.session_state.get('personal_active'))
from app.day_trader.admin_bootstrap_ui import render_admin_bootstrap
render_admin_bootstrap(api, personal)
from app.day_trader.security_center_ui import render_security_center
render_security_center(api, personal, bool(st.session_state.get('is_admin')))
from app.day_trader.admin_console_ui import render_admin_console
render_admin_console(api, personal, bool(st.session_state.get('is_admin')))
if os.getenv('AGENT_MANAGER_UI_ENABLED')=='1' and personal and st.session_state.get('is_admin') is True:
    try:
        from app.ui.agent_manager import render as render_agent_manager
        render_agent_manager(api, personal, True)
    except Exception:
        st.warning('Agent Manager 暫時無法使用，其他功能仍可操作。')
else:
    for key in list(st.session_state):
        if key.startswith('agent_manager_'):st.session_state.pop(key,None)
if not personal:st.caption('目前為公開模式：使用預設選股規則；個人清單、規則與通知需LINE登入並完成密碼設定。')
query,watch,screen,strategy_tab,defensive_tab=st.tabs(['個股 / ETF 查詢','我的追蹤','市場選股','評分與通知設定','逆勢研究'])
with defensive_tab:
    from app.ui.defensive_research import render as render_defensive_research, render_market_ranking, render_line_preferences, render_swing
    individual, market_ranking, line_alerts, swing = st.tabs(['單股統計', '全市場排名', 'LINE 通知', '波段與回測'])
    with individual:
        render_defensive_research(api, personal)
    with market_ranking:
        render_market_ranking(api, personal)
    with line_alerts:
        render_line_preferences(api, personal)
    with swing:
        render_swing(api, personal)
with query:
    from app.ui.query_link import apply_symbol_link
    linked_symbol=apply_symbol_link(st.query_params,st.session_state)
    st.session_state.setdefault('query_symbol','2330')
    if linked_symbol:
        st.caption('已帶入推薦股票代號；按「分析」取得資料，也可自行修改代號。')
    with st.form('query'):
        symbol=st.text_input('代號',key='query_symbol',help='上櫃例如 6488.TWO；美股例如 AAPL、VOO')
        submit=st.form_submit_button('分析')
    if submit:
        requested_symbol=symbol.strip()
        with st.spinner('正在取得行情並安排背景補資料…'):
            st.session_state.result=api('GET','/quote/'+requested_symbol)
            result=api('POST','/fundamentals/request/'+requested_symbol)
        st.session_state.download_result=result
        st.session_state.download_symbol=(result or {}).get('symbol') or requested_symbol
        st.session_state.download_pending=bool(result and result.get('state') in ('queued','running'))
        if result:
            st.info(result['message'])
            if st.session_state.download_pending:st.toast('已開始背景補資料，可繼續查看行情。')
        st.session_state.download_notice_key=None

    @st.fragment(run_every='4s' if st.session_state.get('download_pending') else None)
    def download_progress():
        target=st.session_state.get('download_symbol')
        if not target:return
        previous=st.session_state.get('download_result') or {}
        result=api('GET','/fundamentals/status/'+target) if st.session_state.get('download_pending') else previous
        if not result:return
        st.session_state.download_result=result
        state=result.get('state')
        if state in ('queued','running'):
            st.info('基本面背景更新中；行情已先顯示，完成後將提醒。')
            return
        st.caption(result.get('message','')+f"｜已有資料集 {result.get('available_feeds',0)}/{result.get('total_feeds',0)}；資料集數不代表欄位完整度。")
        source_problem=result.get('official_annual_source',{})
        if source_problem.get('reason'):st.warning(source_problem['reason'])
        cash=result.get('cash_dividend_status',{})
        if cash.get('years'):
            with st.expander(f"年度現金股利支出總額（已有 {cash.get('available_years',0)}/{cash.get('total_years',5)} 年）"):
                st.dataframe([{'年度':r['year'],'現金股利支出（元）':r['value'],'狀態':r['state'],'說明':r['reason'],
                    '來源':r.get('source',''),'可重試倒數（秒）':r.get('retry_after_seconds',0)} for r in cash['years']],hide_index=True)
                st.caption('取完整年度合併現金流量表的實際股利支出；來源金額單位會換算為元。缺欄位不以0代替。')
        official=result.get('official_annual_status',{})
        if official:
            with st.expander('官方年度EPS／ROE下載狀態'):
                st.dataframe([{'欄位':name,'狀態':item.get('status','尚待下載'),'已涵蓋年度':'、'.join(item.get('years',[])),'說明':item.get('reason','')} for name,item in official.items()],hide_index=True)
                pdf=result.get('eps_status',{})
                st.write('TWSE年度EPS PDF備援：',pdf.get('status','尚待下載'))
                if pdf.get('reason'):st.caption(pdf['reason'])
                if pdf.get('status')=='failed' and pdf.get('next_attempt'):
                    import time
                    wait=max(0,int(pdf['next_attempt']-time.time()))
                    st.caption(f'PDF備援約 {wait} 秒後允許下次查詢／排程重試；已有成功資料會保留。')
                if pdf.get('years'):st.caption('PDF已涵蓋年度：'+'、'.join(pdf['years']))
        if result.get('feeds'):
            with st.expander('各資料集最新期間／行情備援狀態'):
                st.dataframe([{'資料集':f['dataset'],'狀態':f['state'],'最新紀錄日':f.get('latest_record_date',''),'保存筆數':f.get('downloaded_records',0),'說明':f.get('reason','')} for f in result['feeds']],hide_index=True)
                daily=result.get('tw_daily_status',{})
                st.write('台股日線備援：',daily.get('status','尚待下載'))
                if daily.get('date'):st.caption(f"備援行情日：{daily['date']}；日線筆數：{daily.get('history_count',0)}")
                if daily.get('reason'):st.caption(daily['reason'])
        failed=[f for f in result.get('feeds',[]) if f.get('state')=='failed']
        partial=[f for f in result.get('feeds',[]) if f.get('state')=='partial']
        if partial:
            with st.expander('分批下載進度（排程會接續）'):
                st.dataframe([{'資料集':f['dataset'],'已保存紀錄':f.get('downloaded_records',0),'待下載區間':f.get('pending_windows',0),'說明':f.get('reason','')} for f in partial],hide_index=True)
        history=result.get('history_status',{})
        if history.get('remaining_months'):
            st.caption(f"歷史日線尚待回補 {history['remaining_months']} 個月份；完成後才依實際日線計算均線。")
        if failed:
            with st.expander('資料來源本批未完成原因'):
                st.dataframe([{'資料集':f['dataset'],'原因':f['reason'],'可重試倒數（秒）':f['retry_after_seconds']} for f in failed],hide_index=True)
        if st.session_state.get('download_pending'):
            st.session_state.download_pending=False
            refreshed=api('GET','/quote/'+target)
            if refreshed:st.session_state.result=refreshed
            st.session_state.download_notice_key='待提醒'
            st.rerun()
    download_progress()
    if st.session_state.get('download_notice_key')=='待提醒':
        result=st.session_state.get('download_result') or {}
        st.toast('本批背景更新完成。' if result.get('state')=='updated' else '本批處理結束，仍有資料待補；請查看缺漏原因。')
        st.session_state.download_notice_key='已提醒'
    d=st.session_state.get('result')
    if d:
        for warning in d.get('warnings', []): st.warning(warning)
        st.subheader(f"{d['name']} · {d['symbol']}")
        st.info(quote_note(d))
        if d.get('price') is None:st.info('目前僅有年度財報，尚無可用行情；下方仍可查看基本面。')
        else:st.metric(f"收盤價（{d['currency']}）",f"{d['price']:.2f}")
        st.caption(f"行情日 {d['date']}｜更新 {format_updated_at(d.get('updated_at'))}｜來源 {d['source']}｜種類 {d['kind']}")
        st.caption('價格口徑：'+d.get('price_basis','Yahoo還原價格用於技術條件；圖表為未還原收盤價'))
        if d['symbol'].endswith(('.TW','.TWO')):
            st.caption('技術均線：最新價格基準還原｜'+d.get('adjustment_reason','公司行動資料待核對'))
            if d.get('freshness'):st.caption('行情有效性：'+d['freshness']['reason']+'｜應有行情日 '+str(d['freshness'].get('expected_date') or '待核對'))
        from app.day_trader.ai_review_ui import render_ai_review
        render_ai_review(api, personal, d)
        if len(d['history']) > 1:
            st.line_chart(pd.DataFrame(d['history'])[['date','close']].set_index('date'))
            if d.get('adjustment_status')=='verified' and d.get('adjusted_history'):
                st.caption('還原歷史價格（以最新收盤日為基準；原始股價與成交量不改寫）')
                st.line_chart(pd.DataFrame(d['adjusted_history'])[['date','adjusted_close']].set_index('date'))
        else:
            st.info('目前僅有單日收盤價，歷史圖表待官方資料補齊。')
        if d.get('kind')=='STOCK':
            st.subheader('近一年基本面（TTM／近365天）')
            trailing=d.get('trailing_details',{})
            eps_key='eps_four_quarter_sum' if d['symbol'].endswith(('.TW','.TWO')) and d.get('eps_basis')!='verified_or_reported_ttm' else 'eps_ttm'
            names={eps_key:'EPS（近四季合計／元每股）' if eps_key=='eps_four_quarter_sum' else 'EPS（TTM／報表幣別每股）','roe_ttm_pct':'ROE（TTM／%）','paid_yield_pct':'近365天已到發放日配息率（%）'}
            st.dataframe([{'項目':label,'數值':trailing.get(key,{}).get('value'),
                '起日':trailing.get(key,{}).get('period_start',''),'迄日':trailing.get(key,{}).get('period_end',''),
                '股價日':trailing.get(key,{}).get('price_date',''),'來源':trailing.get(key,{}).get('source',''),
                '口徑':trailing.get(key,{}).get('basis','缺少可核對的近一年資料')} for key,label in names.items()],hide_index=True)
            st.caption('TTM財報期間與配息365天區間可能不同；多年平均EPS／ROE等個人選股規則仍使用年度資料，不以TTM替代。')
            if eps_key=='eps_four_quarter_sum':st.caption('EPS採近四個完整季度的原公布基本EPS合計；未統一追溯調整股數基準，與財報揭露的TTM EPS可能不同。')
            evidence={names[key]:value.get('calculation') for key,value in trailing.items() if key in names and value.get('calculation')}
            if evidence:
                with st.expander('核對近一年EPS／ROE的計算依據'):
                    st.json(evidence)
        with st.expander('分類與基本面來源 / 期間'):
            labels={'kind':'商品分類','fund_type':'基金類型','eps':'財報累計EPS（元）','pe':'官方本益比','official_yield':'官方公告殖利率（%）','reported_roe':'報表ROE（小數；僅展示）'}
            details=d.get('fundamental_details',{})
            if details:
                st.dataframe([{'項目':labels.get(k,k),'值':str(v['value']),'期間':v.get('period','未提供'),'出表日期':v['as_of'],'說明':v.get('basis',''),'來源':v['source']} for k,v in details.items()],hide_index=True)
            else: st.info('基本面共用快取尚未載入，待排程分批更新。')
            st.caption('此區為官方快照：財報EPS為年初至本季累計，未換算年化或TTM；官方殖利率與期間不明ROE僅供檢視。歷年資料見下方；ETF年度總費用率仍可能缺資料。')
            if d.get('fund_profile'):st.caption(d['fund_profile'].get('note',''))
        rating=d.get('rating')
        if rating:
            st.subheader('多因子分級：'+rating['grade'])
            st.write(f"有效資料分數：{rating['score']}｜資料完整度：{rating['coverage']}%")
            if d.get('annual_sources'):
                with st.expander('歷年基本面與來源（人工匯入另行標示）'):
                    st.dataframe([{k:v for k,v in row.items() if k!='field_sources'} for row in d['annual_sources']],hide_index=True)
                    field_sources=[]
                    for year,row in d.get('annual_rows',{}).items():
                        for field,source in row.get('field_sources',{}).items():
                            field_sources.append({'年度':year,'欄位':{'eps':'年度EPS','roe_pct':'年度ROE'}.get(field,field),
                                '數值':row.get(field),'期間起日':source.get('period_start',row.get('period_start','')),
                                '期間迄日':source.get('period_end',row.get('period_end','')),
                                '單位':source.get('unit',''),'來源':source.get('url',''),
                                '口徑':source.get('basis',''),'資料類型':source.get('provenance','')})
                    if field_sources:
                        st.caption('每個欄位的來源與期間（EPS及ROE可能使用不同來源）')
                        st.dataframe(field_sources,hide_index=True)
                    annual=d.get('annual_rows',{})
                    if annual:
                        labels={'eps':'年度EPS','roe_pct':'ROE（%）','cash_yield_pct':'年度現金殖利率（%）',
                            'cash_dividend_per_share':'年度已到發放日現金股利／股',
                            'operating_cash_flow':'營業現金流','capital_expenditure':'資本支出',
                            'cash_dividends_paid':'現金股利支出','revenue':'年度營收','currency':'幣別'}
                        st.dataframe([{'年度':y,**{label:r.get(key) for key,label in labels.items()},
                            '殖利率口徑':YIELD_BASIS_LABELS.get(yield_basis_of(r),''),
                            '當年實發殖利率（%，備用）':(r.get('cash_yield_pct_paid_year') or {}).get('value')}
                            for y,r in sorted(annual.items(),reverse=True)],hide_index=True)
                    state=d.get('annual_refresh',{})
                    if state.get('updated_at'):st.caption('共用年度資料更新：'+format_updated_at(state['updated_at']))
                    for note in state.get('notes',[]):st.caption(note)
                    st.caption('五年殖利率口徑：優先用公開資訊觀測站股利所屬年度現金股利／該年未還原年底收盤價；未涵蓋全部年度時改用各年已實發現金股利／年底收盤價，兩種口徑不混合平均；美股EPS門檻以USD／股計，台股以TWD／股計。缺少欄位留白，不視為零。')
            st.caption('分數僅計已知資料；必要條件缺漏或行情過舊時，一律不取得買入級別。')
            st.caption(rating.get('reason',''))
            st.dataframe([{'因子':x['label'],'期間（年）':x['years'],'最近年度':x.get('through_year'),'實際值':x['value'],'門檻':str(x['op'])+' '+str(x['threshold']),'結果':'缺資料' if x['passed'] is None else ('符合' if x['passed'] else '未符合'),'口徑':YIELD_BASIS_LABELS.get(x.get('basis'),''),'必要':x['required'],'權重':x['weight']} for x in rating['checks']],hide_index=True)
        quality=d.get('data_quality',{})
        with st.expander('各欄資料狀態與缺漏原因',expanded=bool(quality.get('required_missing'))):
            labels={'available':'可計算','unsupported':'尚未支援','verification_required':'需核對補登',
                    'cooldown':'來源冷卻','not_configured':'來源未設定','history_missing':'歷史／行情不足','missing':'待補資料','queued':'已排程'}
            fields=quality.get('current_fields',[])+quality.get('rule_fields',[])
            st.dataframe([{'項目':x['label'],'狀態':labels.get(x['state'],x['state']),
                '缺漏年度':'、'.join(map(str,x.get('missing_years',[]))),'說明':x['reason']} for x in fields],hide_index=True)
            st.caption('近一年EPS可使用完整近四季基本EPS合計，標示各季與來源；已核對TTM另保留其口徑。年度EPS仍獨立使用。')
        cols=st.columns(2)
        for col,mode,title in zip(cols,['income','swing'],['近一年簡易檢核','波段條件']):
            with col:
                st.markdown('### '+title)
                known=sum(v is not None for v in d[mode]['checks'].values())
                st.write(f"符合 {d[mode]['score']} / {d[mode]['total']}；可判定 {known} 項")
                from app.services.freshness import display_market_usable
                unavailable='行情待更新，暫停判定' if not display_market_usable(d) else '待補期間／來源資料'
                st.table([{'條件':k,'結果':unavailable if v is None else ('符合' if v else '未符合')} for k,v in d[mode]['checks'].items()])
                if mode=='income' and d.get('eps_basis')=='four_quarter_sum':st.caption('「EPS為正」使用上方所列近四季EPS合計。')
        st.caption('近一年配息率為歷史現金配息／目前價格；不是未來收益承諾。ETF 配息不等同總報酬。')
        if personal and st.button('加入我的追蹤'): 
            if api('POST','/watchlist',json={'symbol':d['symbol']}): st.success('已加入')
with watch:
    if not personal:
        st.info('請先在左側完成LINE登入與個人密碼設定，再使用追蹤清單及通知。')
    else:
        items=api('GET','/watchlist')
        if items:
            chosen=st.selectbox('已追蹤標的',items)
            if st.button('移除追蹤'):
                api('DELETE','/watchlist/'+chosen);st.rerun()
        else: st.info('尚無追蹤標的，請先查詢並加入。')
        a,b=st.columns(2)
        if a.button('開啟升降級通知'):
            if api('POST','/notifications',json={'enabled':True}): st.success('已設定；請確認已加入股海燈塔LINE官方帳號為好友。')
        if b.button('關閉升降級通知'):
            if api('POST','/notifications',json={'enabled':False}): st.success('已設定')
with screen:
    report=api('GET','/scan')
    if report:
        st.caption(f"更新 {report.get('updated_at')}｜{report.get('scope')}")
        st.metric('本次有效資料 / 母體' if 'budget_seconds' in report else '36小時內成功更新 / 母體',f"{report.get('fresh_count',0)} / {report.get('universe_size',0)}")
        st.write(f"本次嘗試 {report.get('attempted',0)} 檔；失敗 {len(report.get('failed',[]))} 檔")
        if report.get('ratings'):
            st.subheader('本次批次多因子分級（依你的設定）')
            st.dataframe([{'代號':x['symbol'],'名稱':x['name'],'分級':x['rating']['grade'],'有效資料分數':x['rating']['score'],'完整度':x['rating']['coverage']} for x in report['ratings']],hide_index=True)
        mode=st.radio('篩選模式',['income','swing'],format_func=lambda x:'多因子存股' if x=='income' else '波段',horizontal=True)
        st.dataframe(pd.DataFrame({'符合條件標的':report.get(mode,[])}),use_container_width=True)
        with st.expander('本次失敗代號'): st.write(report.get('failed',[]))
    else: st.info('尚無掃描報告，請先執行排程。')

    st.divider()
    from app.ui.v26_coverage_dashboard import render as render_v26_coverage
    render_v26_coverage(api, personal, bool(st.session_state.get('is_admin')))

with strategy_tab:
    if not personal:
        st.info('請先在左側完成LINE登入與個人密碼設定，再調整個人需求。')
    else:
        from app.services.multifactor import DEFAULT,METRICS
        import copy
        st.subheader('全市場個人排名通知')
        ranking_prefs=api('GET','/recommendations/preferences')
        if ranking_prefs is not None:
            with st.form('ranking_notifications'):
                ranking_enabled=st.checkbox('LINE交易日11:30及19:30接收前10名',value=ranking_prefs.get('enabled',False))
                st.caption('上市＋上櫃個股；11:30採前一交易日收盤，19:30採當日收盤。實際可評估範圍與缺漏數會揭露，不以30檔小批次冒充全市場。')
                st.caption('依下方個人規則排名。原條件無符合時逐輪放寬約10%，最多三輪；有符合即停止，不湊滿10檔。不修改儲存的規則；必要資料缺漏仍不符合，FCF為正與股利覆蓋條件保留。')
                st.caption('每時段1則摘要＋最多10則單股訊息，獨立於升降級每日上限；LINE配額不足時停止。GitHub排程可能延遲，非準點保證。')
                ranking_saved=st.form_submit_button('儲存排名通知')
            if ranking_saved:
                if api('PUT','/recommendations/preferences',json={'enabled':ranking_enabled}):st.success('排名通知設定已儲存。')
        st.divider()
        st.subheader('個人多因子規則')
        st.caption('設定影響你的分級、追蹤通知與全市場排名。條件可新增、刪除、停用、調整門檻、期間、權重及必要條件。')
        if 'strategy_config' not in st.session_state:
            loaded=api('GET','/strategy')
            if isinstance(loaded,dict) and 'stock_rules' in loaded:st.session_state.strategy_config=loaded
        config=st.session_state.get('strategy_config')
        if config:
            names={v:k for k,v in METRICS.items()}
            with st.form('strategy_form'):
                edited=copy.deepcopy(config)
                policy=st.selectbox('資料不足時',['block','available'],index=0 if config['missing_policy']=='block' else 1,format_func=lambda x:'不分級，顯示資料不足' if x=='block' else '只評已有資料，最高為買')
                a,b=st.columns(2)
                buy=a.number_input('買：最低分數',min_value=1.,max_value=99.,value=float(config['buy_score']))
                strong=b.number_input('強力買：最低分數',min_value=2.,max_value=100.,value=float(config['strong_score']))
                for section,title in [('stock_rules','個股條件'),('etf_rules','ETF條件')]:
                    st.markdown('#### '+title)
                    ui=[{**r,'metric':METRICS[r['metric']]} for r in config[section]]
                    permitted=[METRICS[k] for k in METRICS if (k in {'eps_latest','eps_avg','yield_avg','dividend_streak','roe_avg','fcf_positive','fcf_coverage','revenue_cagr','price_ma20','ma20_ma60'}) == (section=='stock_rules') or (section=='etf_rules' and k in {'price_ma20','ma20_ma60'})]
                    frame=st.data_editor(pd.DataFrame(ui),num_rows='dynamic',key='rules_'+section,hide_index=True,column_config={
                        'metric':st.column_config.SelectboxColumn('因子',options=permitted,required=True),
                        'threshold':st.column_config.NumberColumn('門檻',required=True),
                        'years':st.column_config.NumberColumn('期間（年）',min_value=1,max_value=10,step=1,required=True),
                        'op':st.column_config.SelectboxColumn('比較',options=['>','>=','<','<=','=='],required=True),
                        'weight':st.column_config.NumberColumn('權重',min_value=1,max_value=100,required=True),
                        'enabled':st.column_config.CheckboxColumn('啟用',required=True),
                        'required':st.column_config.CheckboxColumn('必要條件',required=True)})
                    edited[section]=frame.to_dict('records')
                st.caption('自由現金流正值條件使用 == 1；覆蓋率使用 ≥ 1。營收5年CAGR需要6個連續年度。年度現金殖利率請使用各年度實際現金股利／一致口徑年度股價；百分比輸入5代表5%。')
                direction=st.selectbox('重要訊號',['both','up'],index=0 if config['notify_direction']=='both' else 1,format_func=lambda x:'升級與降級都通知' if x=='both' else '只通知升級')
                cap=st.number_input('每日重要訊號上限（固定報告另計）',min_value=1,max_value=10,value=int(config['daily_cap']))
                st.caption('預設只通知追蹤標的，同級不重送；首次觀望或資料不足不通知。修改規則後建立新基準，避免設定變動造成洗版。配額或時間用完時，尚未送出的最新變化留待下次檢查。')
                save=st.form_submit_button('儲存個人設定')
            if save:
                try:
                    for section in ('stock_rules','etf_rules'):
                        for r in edited[section]:
                            r['metric']=names[r['metric']];r['years']=int(r['years'])
                    edited.update(missing_policy=policy,buy_score=buy,strong_score=strong,notify_direction=direction,daily_cap=int(cap))
                    from app.services.multifactor import validate
                    validate(edited)
                    result=api('PUT','/strategy',json=edited)
                    if result:
                        st.session_state.strategy_config=result
                        st.session_state.pop('result',None)
                        st.success('已儲存；請重新分析股票，排程通知也會使用新設定。')
                except (ValueError,TypeError,KeyError) as exc:st.error('請填完整規則；'+str(exc))
        st.divider()
        st.subheader('LINE主動助理')
        if 'assistant_config' not in st.session_state:
            loaded=api('GET','/assistant/preferences')
            if isinstance(loaded,dict) and 'daily_brief' in loaded:st.session_state.assistant_config=loaded
        prefs=st.session_state.get('assistant_config')
        if prefs:
            with st.form('assistant_preferences'):
                brief=st.checkbox('沒有單檔訊號時，盤後補一則追蹤摘要',value=prefs['daily_brief'])
                empty=st.checkbox('清單空白時引導建立追蹤（最多7天一次）',value=prefs['empty_reminder'])
                saved=st.form_submit_button('儲存LINE助理設定')
            if saved:
                result=api('PUT','/assistant/preferences',json={'daily_brief':brief,'empty_reminder':empty})
                if result:st.session_state.assistant_config=result;st.success('已儲存LINE助理設定。')
        st.caption('需已開啟LINE通知。平日18:17後檢查，實際推播時間依排程及來源；與升降級訊號共用每日上限，沒有完整資料不給假買入建議。')
        st.divider()
        st.subheader('補登台股年度 EPS 與現金股利支出')
        st.link_button('開啟公開資訊觀測站查核年報','https://mops.twse.com.tw/')
        st.caption('請核對官方完整年度合併財報：EPS填全年基本EPS，不填第四季單季值或TTM；股利支出填現金流量表的全年支付總額。')
        st.caption('EPS以TWD／股計。股利支出會依下方單位換算為元，與自動下載的現金流保持一致。補登只影響你的分級；不會覆蓋共用資料。')
        from app.services.freshness import local_now
        with st.form('annual_supplement_form'):
            supplement_symbol=st.text_input('補登台股代號','2330',key='supplement_symbol')
            unit_label=st.selectbox('這次填寫的現金股利支出單位',['元','千元','百萬元'])
            last_year=local_now().year-1
            edited=st.data_editor(pd.DataFrame([{'year':y,'eps':None,'cash_dividends_paid':None,'source_url':''}
                for y in range(last_year,last_year-10,-1)]),hide_index=True,disabled=['year'],
                column_config={'year':st.column_config.NumberColumn('年度',format='%d'),
                'eps':st.column_config.NumberColumn('全年基本EPS（TWD／股）'),
                'cash_dividends_paid':st.column_config.NumberColumn('全年支付現金股利總額',min_value=0.0),
                'source_url':st.column_config.TextColumn('該年度官方年報／財報HTTPS網址')},key='annual_supplement_grid')
            checked=st.checkbox('我已核對公司、完整年度與合併範圍；股利支出是支付總額，並已選對單位')
            save_supplement=st.form_submit_button('儲存有填寫的年度（保留其他資料）')
        if save_supplement:
            rows=[]
            for _,r in edited.iterrows():
                values={k:float(r[k]) for k in ('eps','cash_dividends_paid') if pd.notna(r[k])}
                if values:rows.append({'year':int(r['year']),**values,'source_url':str(r['source_url'] or '')})
            if not rows:st.error('請至少填入一項年度EPS或股利支出。')
            elif not checked:st.error('請先核對資料並勾選確認。')
            else:
                result=api('PATCH','/annual-supplement/'+supplement_symbol.strip(),json={'confirmed':True,
                    'unit':{'元':'TWD','千元':'TWD_THOUSAND','百萬元':'TWD_MILLION'}[unit_label],'rows':rows})
                if result:
                    st.session_state.pop('result',None)
                    st.success('已補登年度：'+', '.join(result['years'])+'；請重新分析查看個人評分。')
        if st.button('查看我的補登資料'):
            saved=api('GET','/annual-supplement/'+supplement_symbol.strip())
            if saved:
                st.caption('下表股利支出已統一換算為元；重填時請留意單位。')
                st.dataframe(saved['rows'],hide_index=True)
        st.divider()
        st.subheader('核對補登近一年 EPS（台股／美股）')
        st.caption('僅在有可核對的TTM來源時使用。請先確認近四季股數基準一致；不能把全年、第四季單季或不同股數基準的EPS直接當TTM。此處只影響你的近一年EPS，不覆蓋年度資料。')
        with st.form('ttm_eps_form'):
            ttm_symbol=st.text_input('近一年EPS代號','2330',key='ttm_symbol')
            from datetime import timedelta
            from datetime import date
            latest_end=local_now().date().replace(day=1,month=((local_now().month-1)//3)*3+1)-timedelta(days=1)
            latest_start=date(latest_end.year-1,latest_end.month,latest_end.day)+timedelta(days=1)
            ttm_start=st.date_input('TTM期間起日',value=latest_start)
            ttm_end=st.date_input('TTM期間迄日',value=latest_end)
            ttm_value=st.number_input('已核對的近一年EPS（報表幣別／股）',value=None,step=0.01)
            ttm_source=st.text_input('近一年EPS官方財報來源HTTPS網址')
            ttm_check=st.checkbox('我已核對近一年起訖期間與股數基準；數值不是單季或預估EPS')
            ttm_save=st.form_submit_button('儲存已核對的TTM EPS')
        if ttm_save:
            if ttm_value is None or not ttm_check:st.error('請填EPS並核對期間與股數基準。')
            elif api('PUT','/ttm-eps/'+ttm_symbol.strip(),json={'confirmed':True,'value':ttm_value,
                'period_start':str(ttm_start),'period_end':str(ttm_end),'source':ttm_source}):
                st.session_state.pop('result',None);st.success('TTM EPS已保存，請重新分析。')
        st.divider()
        st.subheader('台股TTM EPS：獲利與加權股數核對計算')
        st.caption('適用於你已核對四個完整單季、普通股可分配損益與同一拆配股基準的情況。程式檢查期間、單位與算式；財報內容及重編股數依據由你核對，不代表系統自動查證。')
        with st.form('ttm_components_form'):
            proof_symbol=st.text_input('核對計算股票代號','6488.TWO',key='proof_symbol')
            from datetime import date,timedelta
            end=local_now().date().replace(day=1,month=((local_now().month-1)//3)*3+1)-timedelta(days=1)
            last_q=(end.year*4+(end.month-1)//3)
            defaults=[]
            for i in range(3,-1,-1):
                y,q=divmod(last_q-i,4)
                start=date(y,q*3+1,1)
                end_month=(q+1)*3
                stop=date(y+1,1,1)-timedelta(days=1) if end_month==12 else date(y,end_month+1,1)-timedelta(days=1)
                defaults.append({'period_start':str(start),'period_end':str(stop),'ordinary_profit':None,
                    'weighted_average_shares':None,'reported_basic_eps':None,'source':''})
            proof_frame=pd.DataFrame(defaults)
            for key in ('ordinary_profit','weighted_average_shares','reported_basic_eps'):proof_frame[key]=proof_frame[key].astype(float)
            proof_rows=st.data_editor(proof_frame,num_rows='fixed',hide_index=True,key='ttm_components_grid',column_config={
                'period_start':st.column_config.TextColumn('單季起日'),'period_end':st.column_config.TextColumn('單季迄日'),
                'ordinary_profit':st.column_config.NumberColumn('普通股可分配損益'),
                'weighted_average_shares':st.column_config.NumberColumn('加權平均普通股股數',min_value=0.0),
                'reported_basic_eps':st.column_config.NumberColumn('同基準單季基本EPS（選填）'),
                'source':st.column_config.TextColumn('該季財報HTTPS來源')})
            st.caption('損益須歸屬普通股，並已處理特別股等調整；股數須為單季加權平均股數。單季基本EPS為選填，僅用來交叉檢查算式。每季須附財報來源，不能填年初累計損益。')
            proof_money=st.selectbox('四季損益單位',['元','千元','百萬元'],key='proof_money')
            proof_shares=st.selectbox('四季股數單位',['股','千股','百萬股'],key='proof_shares')
            proof_basis_source=st.text_input('同一拆配股基準／重編依據的財報HTTPS網址')
            proof_basis_date=st.date_input('股數基準核對日期',value=local_now().date())
            proof_income_checked=st.checkbox('我已核對為歸屬普通股可分配損益，並已處理特別股等調整')
            proof_shares_checked=st.checkbox('我已核對四季股數均已依同一拆股／配股基準調整，並提供依據')
            proof_checked=st.checkbox('我已核對股票、四個連續單季、幣別及單位')
            proof_submit=st.form_submit_button('驗證算式並儲存我的TTM EPS')
        if proof_submit:
            quarters=[]
            for _,row in proof_rows.iterrows():
                item={'period_start':str(row['period_start']),'period_end':str(row['period_end']),'source':str(row['source'] or '')}
                for key in ('ordinary_profit','weighted_average_shares','reported_basic_eps'):
                    item[key]=float(row[key]) if pd.notna(row[key]) else None
                quarters.append(item)
            result=api('PUT','/ttm-eps-components/'+proof_symbol.strip(),json={'quarters':quarters,'currency':'TWD',
                'money_unit':{'元':'TWD','千元':'TWD_THOUSAND','百萬元':'TWD_MILLION'}[proof_money],
                'share_unit':{'股':'SHARES','千股':'THOUSAND_SHARES','百萬股':'MILLION_SHARES'}[proof_shares],
                'share_basis_source':proof_basis_source,'share_basis_date':str(proof_basis_date),
                'ordinary_profit_confirmed':proof_income_checked,'share_basis_confirmed':proof_shares_checked,'confirmed':proof_checked})
            if result:
                st.session_state.pop('result',None)
                st.success(f"核對計算TTM EPS：{result['value']:.4f} 元／股，已保存為你的核對資料。")
                st.json(result['calculation'])
        st.divider()
        st.subheader('匯入個人年度歷史資料')
        st.info('共用資料已分批下載；仍缺的年度欄位可由官方年報核對後補登或匯入。人工資料不代表系統已自動驗證，只影響你的分級。')
        columns='year,eps,roe_pct,cash_yield_pct,cash_dividend_per_share,operating_cash_flow,capital_expenditure,cash_dividends_paid,revenue,source_url\n'
        st.download_button('下載空白CSV欄位範本',columns,'annual_history_template.csv','text/csv')
        st.caption('每列一個完整西元年度、每年附來源網址，空白表示缺值。ROE及殖利率用百分點；資本支出填正數支出。營收、營業現金流、資本支出、支付現金股利總額必須同幣別同單位、同合併範圍。現金股利每股與總額不可混填。')
        with st.form('annual_import'):
            import_symbol=st.text_input('匯入股票代號','2330',key='annual_symbol')
            uploaded=st.file_uploader('年度CSV（128KiB內，最多15年）',type=['csv'])
            import_ok=st.form_submit_button('驗證並取代這檔的個人年度資料')
        if import_ok:
            if uploaded is None:st.error('請選擇CSV')
            elif uploaded.size>131072:st.error('CSV超過128KiB')
            else:
                result=api('POST','/annual/'+import_symbol.strip(),data=uploaded.getvalue())
                if result:
                    st.session_state.pop('result',None)
                    st.success('已匯入年度：'+', '.join(result['years'])+'；請重新分析。')
        if st.button('載入我的追蹤分級（只讀快取）'):
            results=api('GET','/ratings')
            if results:
                st.dataframe([{'代號':x['symbol'],'名稱':x['name'],'分級':x['rating']['grade'],'有效資料分數':x['rating']['score'],'完整度':x['rating']['coverage']} for x in results],hide_index=True)

        st.divider()
        st.subheader('修改個人密碼')
        with st.form('change_own_password'):
            current_pw=st.text_input('目前密碼',type='password',max_chars=8)
            next_pw=st.text_input('新的8位數字密碼',type='password',max_chars=8)
            next_confirm=st.text_input('再次確認新密碼',type='password',max_chars=8)
            change_pw=st.form_submit_button('修改密碼')
        if change_pw:
            if next_pw!=next_confirm:st.error('兩次新密碼不一致')
            elif api('POST','/auth/password/change',json={'current_password':current_pw,'new_password':next_pw}):st.success('密碼已修改，其他登入工作階段將失效。')


if personal:
    with st.expander('我的帳戶資訊（管理者設定用）'):
        if st.button('顯示我的LINE識別碼'):
            account=api('GET','/me')
            if account:st.code(account['user'],language=None)


if personal and st.session_state.get('is_admin'):
    with st.expander('管理者：資料更新與系統狀態'):
        if st.button('檢查資料更新狀態'):
            status=api('GET','/admin/status')
            if status:st.session_state.operations_status=status
        status=st.session_state.get('operations_status')
        if status:
            left,right=st.columns(2)
            left.metric('有效查詢需求',status['queue_symbols'])
            right.metric('最早需求距今（小時）',status['oldest_request_age_hours'])
            st.caption(status['queue_scope'])
            st.write('來源設定：',status['source_configured'])
            if status.get('feature_readiness'):
                st.write('功能啟用條件（設定存在不代表已通過實際測試）：')
                st.json(status['feature_readiness'])
            st.write('今日來源請求／本系統上限：',status['daily_provider_requests'])
            st.write('來源可重試倒數（秒）：',status['source_retry_after_seconds'])
            st.dataframe([{'工作':name,'最後結束':item.get('updated_at','尚無紀錄'),
                '狀態':item.get('state','詳見紀錄')} for name,item in status['jobs'].items()],hide_index=True)
            st.write('最近掃描：',status['scan'])
            st.caption(status['field_coverage_scope'])
            st.dataframe([{'欄位':x['label'],'有值檔數':x['known'],'抽樣檔數':x['sampled'],'完整率（%）':x['coverage_pct']} for x in status['field_coverage_sample']],hide_index=True)
            st.caption(f"資料集抽樣 {status['feed_states_sampled']} 筆（上限 {status['feed_sample_limit']}）；成功 {status['feed_ok']}，失敗 {status['feed_failed']}。")

# 模擬交易中心：獨立於研究評級，不執行真實券商委託。
if personal:
    with st.expander('🧪 模擬交易中心（僅供測試）', expanded=False):
        st.warning('自填價格立即模擬成交；已估算手續費、賣出交易稅與同日配對的當沖減半稅，尚未支援滑價、自動停損出場及特殊商品規則。')
        if st.button('讀取模擬帳戶', key='paper_refresh'):
            st.session_state.paper_account=api('GET','/paper/account')
        paper=st.session_state.get('paper_account')
        if not paper:
            st.caption('若尚未開立模擬帳戶，可建立獨立測試資金。')
            with st.form('paper_create'):
                capital=st.number_input('模擬初始資金（NT$）',min_value=1000,max_value=100000000,value=1000000,step=10000)
                create=st.form_submit_button('建立模擬帳戶')
            if create:
                if api('POST','/paper/account',json={'starting_cash':capital}):
                    st.session_state.paper_account=api('GET','/paper/account')
                    st.rerun()
        else:
            st.metric('模擬現金餘額（已扣模擬稅費）',paper['cash'])
            limits=paper.get('risk_limits') or {}
            st.caption(f"單筆金額上限：{limits.get('max_order_value','未提供')} 元｜單檔持倉上限：{limits.get('max_position_value','未提供')} 元")
            current_fee=paper.get('fee_settings') or {}
            with st.form('paper_fee_settings'):
                fee_mode=st.selectbox('手續費模式',['STANDARD','CUSTOM'],index=0 if current_fee.get('mode')!='CUSTOM' else 1,
                    format_func=lambda x:'標準費率 0.1425%' if x=='STANDARD' else '自訂折扣')
                fee_discount=st.number_input('手續費折扣倍率（1＝無折扣，0.6＝六折）',
                    min_value=0.01,max_value=1.0,value=float(current_fee.get('discount','1')),step=0.05)
                fee_min=st.number_input('最低手續費（元；依券商方案調整）',min_value=0.0,max_value=10000.0,
                    value=float(current_fee.get('minimum_fee','20')),step=1.0)
                save_fee=st.form_submit_button('儲存我的模擬手續費設定')
            if save_fee:
                if api('PUT','/paper/fees',json={'mode':fee_mode,'discount':str(fee_discount),'minimum_fee':str(fee_min)}):
                    st.session_state.paper_account=api('GET','/paper/account');st.rerun()
            st.dataframe(paper.get('positions',[]),hide_index=True)
            if paper.get('recent_orders'):
                st.caption('最近30筆模擬成交；舊版委託未保存的費用不補算。')
                st.dataframe(paper['recent_orders'],hide_index=True)
            rules=api('GET','/paper/risk-rules') or {}
            with st.form('paper_risk_rules'):
                st.markdown('**當沖風控規則**（依 day-trader-skill 改寫）')
                c1,c2,c3=st.columns(3)
                r_loss=c1.number_input('每筆最大虧損（元）',min_value=1.0,value=float(rules.get('max_loss_per_trade','10000')),step=500.0)
                r_daily=c2.number_input('當日虧損上限（元）',min_value=1.0,value=float(rules.get('max_daily_loss','30000')),step=500.0)
                r_trades=c3.number_input('每日最多進場筆數',min_value=1,max_value=50,value=int(rules.get('max_trades_per_day',3)))
                c4,c5=st.columns(2)
                r_rr=c4.number_input('最低報酬風險比（扣費稅）',min_value=0.0,max_value=100.0,value=float(rules.get('min_reward_risk','1.2')),step=0.1)
                r_buffer=c5.number_input('現金保留比例（%）',min_value=0.0,max_value=99.99,value=float(rules.get('cash_buffer_pct','10')),step=1.0)
                c6,c7=st.columns(2)
                r_before=c6.text_input('最早進場時間',rules.get('no_entries_before','09:05'))
                r_after=c7.text_input('最晚進場時間（不含）',rules.get('no_entries_after','13:00'))
                r_require=st.checkbox('買進一定要先試算並通過風控',value=rules.get('require_plan_for_buy',True))
                save_rules=st.form_submit_button('儲存風控規則')
            if save_rules:
                if api('PUT','/paper/risk-rules',json={'max_loss_per_trade':f'{r_loss:.2f}','max_daily_loss':f'{r_daily:.2f}',
                        'max_trades_per_day':int(r_trades),'min_reward_risk':f'{r_rr:.2f}','cash_buffer_pct':f'{r_buffer:.2f}',
                        'no_entries_before':r_before.strip(),'no_entries_after':r_after.strip(),'require_plan_for_buy':r_require}):
                    st.success('風控規則已儲存')
            if not paper.get('halted'):
                # Sizing and execution share one form, so the plan executed is always the one
                # computed from the values on screen at that moment.
                with st.form('paper_plan'):
                    st.markdown('**依停損試算張數**（停損決定張數，先過風控才能買；停損只用於試算，不會自動出場）')
                    p1,p2,p3=st.columns(3)
                    plan_symbol=p1.text_input('台股代號','2330.TW',key='plan_symbol')
                    plan_asset=p2.selectbox('商品類別',['STOCK','ETF'],key='plan_asset',format_func=lambda x:'普通股票' if x=='STOCK' else 'ETF')
                    plan_mode=p3.selectbox('交易方式',['REGULAR','ODD_LOT','DAY_TRADE'],key='plan_mode',format_func=lambda x:{'REGULAR':'一般整股','ODD_LOT':'盤中零股','DAY_TRADE':'當沖（當日平倉）'}[x])
                    q1,q2,q3=st.columns(3)
                    plan_entry=q1.number_input('進場價',min_value=0.01,value=100.0,step=0.5,format='%.2f')
                    plan_stop=q2.number_input('停損價',min_value=0.01,value=98.0,step=0.5,format='%.2f')
                    plan_target=q3.number_input('停利價',min_value=0.01,value=104.0,step=0.5,format='%.2f')
                    b1,b2=st.columns(2)
                    run_plan=b1.form_submit_button('試算並檢查風控')
                    run_execute=b2.form_submit_button('依目前試算結果模擬買進')
                plan_inputs=(plan_symbol.strip(),plan_asset,plan_mode,f'{plan_entry:.2f}',f'{plan_stop:.2f}',f'{plan_target:.2f}')
                if run_plan:
                    st.session_state.paper_plan=api('POST','/paper/plans',json={'symbol':plan_inputs[0],'asset_type':plan_asset,
                        'order_mode':plan_mode,'entry':plan_inputs[3],'stop':plan_inputs[4],'target':plan_inputs[5]})
                    st.session_state.paper_plan_inputs=plan_inputs
                plan_result=st.session_state.get('paper_plan')
                same_inputs=st.session_state.get('paper_plan_inputs')==plan_inputs
                if run_execute:
                    if not plan_result or not plan_result.get('plan_id'):
                        st.error('請先試算並取得 PASS。')
                    elif not same_inputs:
                        st.error('畫面上的數值和上次試算不同，請重新試算後再買進。')
                    else:
                        done=api('POST',f"/paper/plans/{plan_result['plan_id']}/execute")
                        if done:
                            st.success('模擬買進完成：'+done['status']+('（已執行過）' if done.get('duplicate') else ''))
                            st.session_state.paper_plan=None
                            st.session_state.paper_account=api('GET','/paper/account')
                            plan_result=None
                if plan_result and not same_inputs:
                    st.info('輸入已變更，請重新試算。')
                    plan_result=None
                if plan_result:
                    sized=plan_result.get('plan') or {}
                    if plan_result.get('verdict')=='PASS':
                        st.success(f"PASS｜{sized.get('symbol')}｜進場 {sized.get('entry')}／停損 {sized.get('stop')}／停利 {sized.get('target')}｜{sized.get('shares')} 股｜停損虧損約 {sized.get('estimated_stop_loss_twd')} 元｜停利淨賺約 {sized.get('net_profit_at_target_twd')} 元｜報酬風險比（扣費稅）{sized.get('net_reward_risk_display')}｜限制來源：{sized.get('binding_limit')}")
                    else:
                        st.error('BLOCK｜'+'；'.join(plan_result.get('reasons',[])))
                    if plan_result.get('checks'):
                        st.dataframe([{'檢查':c['check'],'結果':'通過' if c['ok'] else '阻擋','說明':c['detail']} for c in plan_result['checks']],hide_index=True)
            if paper.get('halted'):
                st.error('此模擬帳戶已停止新增委託。')
            else:
                with st.form('paper_order'):
                    order_symbol=st.text_input('台股代號','2330.TW',key='paper_symbol')
                    asset_type=st.selectbox('商品類別',['STOCK','ETF'],format_func=lambda x:'普通股票' if x=='STOCK' else 'ETF')
                    order_mode=st.selectbox('交易方式',['ODD_LOT','REGULAR','AFTER_HOURS','DAY_TRADE'],format_func=lambda x:{'REGULAR':'一般整股','ODD_LOT':'盤中零股','AFTER_HOURS':'盤後定價','DAY_TRADE':'當沖（模擬；不核對資格）'}[x])
                    st.caption('未加市場尾碼視為上市 .TW；上櫃請輸入 .TWO。整股每筆為1000股的倍數；零股為1至999股。')
                    order_side=st.selectbox('方向',['BUY','SELL'],format_func=lambda x:'買進' if x=='BUY' else '賣出')
                    order_qty=st.number_input('股數',min_value=1,max_value=1000000,value=100,step=1)
                    order_price=st.number_input('假設成交單價（NT$）',min_value=0.0001,value=100.0,step=0.5,format='%.4f')
                    order_key=st.text_input('委託識別碼（同一筆請勿更換）',max_chars=80,help='重送相同識別碼不會重複成交')
                    confirm=st.checkbox('我了解這是自填價格的模擬成交，不是實盤委託')
                    send=st.form_submit_button('執行模擬成交')
                if send:
                    if not confirm or not order_key.strip():st.error('請勾選確認並填入唯一委託識別碼')
                    else:
                        result=api('POST','/paper/orders',json={'client_order_id':order_key.strip(),'symbol':order_symbol.strip(),
                            'side':order_side,'quantity':order_qty,'price':str(order_price),'asset_type':asset_type,'order_mode':order_mode})
                        if result:
                            st.success('模擬委託已處理：'+result['status']+('（重複識別碼，未再次成交）' if result['duplicate'] else ''))
                            st.session_state.paper_account=api('GET','/paper/account')
            if st.button('緊急停止模擬交易',key='paper_halt',disabled=paper.get('halted',False)):
                if api('POST','/paper/halt'):
                    st.session_state.paper_account=api('GET','/paper/account')
                    st.rerun()

if personal:
    with st.expander('📊 四模式研究排名（綜合／長期／波段／當沖）',expanded=False):
        opts=api('GET','/four-rankings/preferences') or {}
        enabled=st.checkbox('加入交易日11:30／19:30 LINE四榜摘要（有有效報告時才推播）',
                           value=opts.get('enabled',False),key='four_ranking_push')
        if st.button('儲存四榜通知設定',key='four_rankings_save'):
            if api('PUT','/four-rankings/preferences',json={'enabled':enabled}):
                st.success('四榜通知設定已儲存')
        if st.button('更新四榜研究報告',key='four_rankings_refresh'):
            with st.spinner('正在以追蹤清單的現有資料產生研究報告…'):
                st.session_state.four_rankings_report=api('POST','/four-rankings/refresh')
        report=st.session_state.get('four_rankings_report') or {}
        st.caption(report.get('scope_label','個人追蹤清單（最多30檔台股）；非全市場排名'))
        if report.get('score_basis'):st.caption(report['score_basis'])
        if not report.get('as_of'):
            st.info('尚無可用行情，請先加入追蹤清單並查詢股票資料，再更新研究報告。波段使用已驗證日線條件；當沖待接分鐘行情。')
        else:
            st.caption('資料時間：'+str(report['as_of'])+'｜僅供研究，不會觸發委託')
            tabs=st.tabs(['綜合前10','長期前10','波段前10','當沖前10'])
            for tab,mode in zip(tabs,['combined','long_term','swing','intraday']):
                with tab:
                    rows=report.get('rankings',{}).get(mode,[])
                    if rows:st.dataframe(rows,hide_index=True,use_container_width=True)
                    else:st.warning((report.get('mode_messages') or {}).get(mode,'本模式資料不足，暫不排名'))
        if report.get('skipped'):
            skipped=report['skipped']
            st.caption(f"檢查 {report.get('symbols_checked',0)} 檔｜缺行情 {skipped.get('missing_quote',0)}｜舊行情 {skipped.get('stale_quote',0)}｜基本面未齊 {skipped.get('missing_fundamentals',0)}｜日線條件未齊 {skipped.get('missing_daily_conditions',0)}")


