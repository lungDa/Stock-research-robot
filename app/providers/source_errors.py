"""Safe diagnostic categories. Never persist raw exception text or response bodies."""
import json
import requests
from app.providers.bounded_http import ResourceLimitError

CONTRACTS={
 'Cash-flow split table mismatch':'現金流量表科目與金額表格無法逐列對齊',
 'Cash-flow company metadata mismatch':'現金流量表公司標題與欄位不符',
 'Cash-flow catalog mismatch':'無法核對官方現金流量表目錄',
 'Cash-flow report period mismatch':'官方回應的年度／季別與請求不符',
 'Not a cash-flow statement':'官方回應不是現金流量表',
 'Cash-flow unit mismatch':'現金流量表幣別／金額單位未通過核對',
 'Ambiguous cash-flow company columns':'現金流量表公司欄位重複，無法唯一對應',
 'Invalid cash-flow number':'現金股利支出數字格式未通過核對',
 'Cash-flow table limit':'現金流量表超過大小或表格處理預算',
 'Official catalog contract changed':'官方目錄的指標名稱／單位無法辨識',
 'Invalid company lookup':'公司查詢回應格式不符',
 'Company identity missing or ambiguous':'公司查詢沒有唯一符合的股票代號',
 'Annual unit mismatch':'年度數值單位不符',
 'Not cumulative Q4':'回應不是第4季累計全年口徑',
 'Invalid annual periods':'年度座標格式不符',
 'Expected full-year Q4 cumulative periods':'年度座標不是完整Q4期間',
 'Company series does not match verified identity':'數值序列的公司識別不符',
 'Company identity metadata mismatch':'公司代號與回應中繼資料不符',
 'Verified company display mismatch':'既有公司識別與目標股票代號不符或格式無效',
 'displayCompanyId metadata type mismatch':'公司代號欄位 displayCompanyId 不是預期的陣列',
 'displayCompanyId metadata count mismatch':'公司代號欄位 displayCompanyId 不是單一公司',
 'displayCompanyId metadata identity mismatch':'公司代號欄位 displayCompanyId 與已核對身分不符',
 'checkedNameList metadata type mismatch':'公司名稱欄位 checkedNameList 不是預期的陣列',
 'checkedNameList metadata count mismatch':'公司名稱欄位 checkedNameList 不是單一公司',
 'checkedNameList metadata identity mismatch':'公司名稱欄位 checkedNameList 與已核對身分不符',
 'Company code cannot be bound to this series':'數值序列無法綁定已核對的公司代號',
 'No usable completed annual periods':'回應沒有可使用的完整年度數值',
 'No unambiguous full-year EPS table':'PDF沒有可辨識的完整年度EPS表',
 'Company identity mismatch':'PDF股票代號不符',
 'Missing report date':'PDF缺少唯一產製日期',
 'Stale or future report':'PDF產製日期過舊或在未來',
 'Invalid PDF':'回應不是允許的PDF',
 '沒有可解析的基本面資料':'回應有資料但沒有可辨識的代號、日期或EPS欄位（欄位名稱可能已變更）',
 '市場來源未回傳JSON陣列':'來源沒有回傳JSON陣列，可能是錯誤頁或格式已變更',
 '市場資料必須為JSON物件陣列':'JSON陣列內不是物件紀錄',
 '市場JSON紀錄缺少分隔逗號':'JSON紀錄格式不完整',
 '市場JSON陣列末尾有多餘逗號':'JSON紀錄格式不完整',
 '市場JSON陣列後有額外內容':'JSON陣列後有多餘內容',
 # Defensive adjusted history (jobs/refresh_defensive_history.py, providers/corporate_actions.py).
 'invalid adjusted history':'歷史日線回應不是資料陣列',
 'adjusted history company mismatch':'歷史日線含其他公司代號',
 'adjusted history date is outside verified sessions':'歷史日線出現非交易日或超出請求區間的日期',
 'invalid adjusted price':'歷史日線開盤或收盤價為 0、空白或無效（可能是無成交日）',
 'conflicting adjusted history rows':'同一天有兩筆不同的日線',
 'latest verified session is missing':'日線缺最新交易日（可能當天無成交）',
 'verified historical trading calendar required':'缺少已核對的歷史交易日曆',
 'corporate action previous trading session is missing':'公司行動前一個交易日沒有日線',
 'unexplained adjusted price jump':'還原後日線有超過 30% 的不明跳動',
 'whole company action catalog is empty or invalid':'全市場公司行動目錄為空或格式不符',
 'invalid event response':'公司行動回應不是資料陣列',
 'invalid event row':'公司行動回應有無效列',
 'event company mismatch':'公司行動含其他公司代號',
 'conflicting event references':'同一天有兩筆不同的公司行動',
 'invalid reference price':'公司行動參考價無效',
 'whole-market event catalog is empty or invalid':'全市場公司行動目錄為空或格式不符',
 'whole-market event catalog has no valid rows':'全市場公司行動目錄沒有有效列',
 'unrecognised company id in catalog':'公司行動目錄有無法辨識的代號',
 '公司行動資料尚未涵蓋整段日線':'公司行動資料尚未涵蓋整段日線',
 '事件日期／前收盤價無法與日線核對':'公司行動日期或前收盤價無法與日線核對',
 '還原係數無效':'還原係數無效',
 '還原股價無效':'還原股價無效',
}

def describe(exc,stage):
    status=getattr(exc,'status',None) or getattr(getattr(exc,'response',None),'status_code',None)
    try:status=int(status)
    except (TypeError,ValueError):status=None
    if status is not None and not 100<=status<=599:status=None
    if isinstance(exc,requests.Timeout):code='timeout';reason='連線或讀取逾時'
    elif isinstance(exc,requests.ConnectionError):code='connection';reason='網路／DNS／TLS連線失敗'
    elif status:code='http_'+str(int(status));reason='來源HTTP狀態 '+str(int(status))
    elif isinstance(exc,json.JSONDecodeError):code='json';reason='來源未回傳有效JSON，可能回傳HTML錯誤頁'
    elif isinstance(exc,ResourceLimitError):code='budget';reason='回應超過本批大小或時間預算'
    else:code='contract';reason=CONTRACTS.get(str(exc),'回應未通過格式或數值核對')
    return {'error_code':code,'stage':stage,'reason':stage+'：'+reason}
