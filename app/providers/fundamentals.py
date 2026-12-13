"""共用官方基本面快取。僅排程下載；查詢與LINE不增加外部請求。"""
import re,unicodedata
import time
from datetime import date
from app.db import get, get_many, put_many
from app.providers.taiwan_official import numeric, trading_date
from app.services.freshness import local_now

VERSION = 2
TW = 'https://openapi.twse.com.tw/v1/'
OTC = 'https://www.tpex.org.tw/openapi/v1/'
# 依序輪替，每次最多兩個端點。每個來源只保留解析後的必要欄位。
FEEDS = [('TW', 'fund', TW+'opendata/t187ap47_L'),
         ('TW', 'eps', TW+'opendata/t187ap06_L_ci'),
         ('TWO', 'eps', OTC+'mopsfin_t187ap06_O_ci'),
         ('TW', 'valuation', TW+'exchangeReport/BWIBBU_ALL'),
         ('TWO', 'valuation', OTC+'tpex_mainboard_peratio_analysis'),
         ('TW', 'roe_report', TW+'opendata/t187ap29_C_L'),
         ('TWO', 'roe_report', OTC+'mopsfin_t187ap29_C_O')]
for sector in ('basi', 'bd', 'fh', 'ins', 'mim'):
    FEEDS += [('TW', 'eps', TW+'opendata/t187ap06_L_'+sector),
              ('TWO', 'eps', OTC+'mopsfin_t187ap06_O_'+sector)]


# TPEx publishes these income-statement sectors even when no OTC company
# belongs to them (observed 2026-12: banks, financial holdings, insurance,
# other). Each then returns one row where everything except the report date
# is blank. The same endpoints with an 'A' suffix behave identically.
TPEX_EMPTY_SECTORS = ('basi', 'fh', 'ins', 'mim')
_DATE_KEYS = ('Date', '出表日期')
_PLACEHOLDER_HEADERS = (('SecuritiesCompanyCode', '公司代號'), ('CompanyName', '公司名稱'),
                        ('Year', '年度'), ('Season', '季別'),
                        ('基本每股盈餘（元）', '基本每股盈餘(元)'))


def tpex_empty_sector(url):
    return any(url in (OTC+'mopsfin_t187ap06_O_'+s, OTC+'mopsfin_t187ap06_O_'+s+'A')
               for s in TPEX_EMPTY_SECTORS)


def is_empty_placeholder(payload, url):
    """True only for a complete official 'no companies' response.

    Header presence is checked directly (not through pick(), which treats a
    missing header like a blank value), so a renamed or removed column still
    surfaces as a format failure instead of being hidden as an empty sector.
    """
    if not tpex_empty_sector(url) or not payload.get('complete'):
        return False
    records = payload.get('records')
    if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict):
        return False
    row = records[0]
    dates = [row[key] for key in _DATE_KEYS if key in row]
    if len(dates) != 1:
        return False
    try:
        trading_date(dates[0])
    except (ValueError, TypeError):
        return False
    if not all(any(key in row for key in aliases) for aliases in _PLACEHOLDER_HEADERS):
        return False
    return all(value == '' for key, value in row.items() if key not in _DATE_KEYS)


def pick(row, *keys):
    def canonical(value):return re.sub(r'\s+','',unicodedata.normalize('NFKC',str(value)))
    wanted={canonical(key) for key in keys}
    values=[value for key,value in row.items() if canonical(key) in wanted and value not in ('',None)]
    # Conflicting aliases must not silently choose a different financial value.
    return values[0] if values and len({canonical(value) for value in values})==1 else None


def parse(row, market, category, source, now):
    code = str(pick(row, '基金代號' if category=='fund' else '公司代號',
                    'Code', 'SecuritiesCompanyCode') or '').strip()
    if not re.fullmatch(r'\d{4,6}[A-Z]?', code): return None
    try: asof = trading_date(pick(row, '出表日期', 'Date'))
    except (ValueError, TypeError): return None
    if asof > local_now().date().isoformat(): return None
    meta = {'source': source, 'as_of': asof, 'fetched_at': now}
    fields = {}
    name = pick(row, '基金簡稱', '公司名稱', 'Name', 'CompanyName') or code
    if category=='fund':
        # 商品明文描述才能分類；不以00開頭猜ETF，不把ETN/REIT當ETF。
        description = str(row.get('基金類型', ''))
        english = str(row.get('基金英文名稱',''))
        is_etf = ('ETF' in description.upper() or '交易所交易基金' in description or
                  '指數股票型基金' in description or bool(re.search(r'\bETF\b',english,re.I)))
        if is_etf and '連結' not in description and 'ETN' not in description.upper():
            fields['kind'] = {**meta, 'value': 'ETF'}
        fields['fund_type'] = {**meta, 'value': description}
    else:
        if not re.fullmatch(r'\d{4}', code): return None
        fields['kind'] = {**meta, 'value': 'STOCK'}
    if category=='eps':
        try:
            year = int(pick(row, '年度', 'Year')); year += 1911 if year<1911 else 0
            quarter = int(pick(row, '季別', 'Season'))
            if quarter not in (1,2,3,4) or not 2000<=year<=local_now().date().year: return None
        except (ValueError, TypeError): return None
        value = numeric(pick(row,'基本每股盈餘（元）','基本每股盈餘(元)'))
        if value is not None:
            fields['eps'] = {**meta, 'value': value, 'period': f'{year}Q{quarter}',
                             'basis': '財報年初至本季累計；非近四季EPS'}
    elif category=='valuation':
        pe = numeric(pick(row, 'PEratio', 'PriceEarningRatio'))
        dy = numeric(pick(row, 'DividendYield', 'YieldRatio'))
        if pe is not None and pe>0: fields['pe'] = {**meta, 'value': pe}
        # 官方殖利率口徑獨立顯示，不冒充近一年實際配息率。
        if dy is not None and dy>=0: fields['official_yield'] = {**meta, 'value': dy,
            'basis': '交易所公告殖利率；不等同近一年已發配息／目前價格'}
    elif category=='roe_report':
        value = numeric(pick(row, '股東權益報酬率(%)', '股東權益報酬率'))
        if value is not None:
            fields['reported_roe'] = {**meta, 'value': value/100,
                'basis': '董事酬金報表所列ROE；來源未提供明確財報期間，僅展示不參與篩選'}
    return code, {'name': name, 'fields': fields}


def merge(market, rows, category, source, now):
    key = 'fundamentals:index:'+market
    index = get(key, {})
    count = 0
    entries = [entry for row in rows if (entry := parse(row,market,category,source,now)) is not None]
    history_keys = list(dict.fromkeys('eps:official:'+code+'.'+market for code,entry in entries
        if entry['fields'].get('eps',{}).get('period','').endswith('Q4')))
    histories = {}
    for offset in range(0,len(history_keys),80):
        histories.update(get_many(history_keys[offset:offset+80]))
    writes = {}
    expected={'eps':('eps',),'valuation':('pe','official_yield'),
              'roe_report':('reported_roe',),'fund':('fund_type',)}
    for code, entry in entries:
        eps=entry['fields'].get('eps',{})
        if eps.get('period','').endswith('Q4'):
            history_key='eps:official:'+code+'.'+market
            history=histories.setdefault(history_key,{'rows':{}});year=eps['period'][:4]
            old=history['rows'].get(year,{})
            if eps['as_of']>=old.get('as_of',''):
                history['rows'][year]={**old,'eps':eps['value'],'as_of':eps['as_of'],'currency':'TWD',
                    'source_url':source,'provenance':'official_Q4','period_end':year+'-12-31',
                'field_sources':{**old.get('field_sources',{}),'eps':{'url':source,'as_of':eps['as_of'],'unit':'TWD_PER_SHARE','basis':eps['basis'],
                    'provenance':'official_Q4','period_start':year+'-01-01','period_end':year+'-12-31'}}}
                writes[history_key]=history
        existing = index.setdefault(code, {'name': entry['name'], 'fields': {}})
        for field, value in entry['fields'].items():
            old = existing['fields'].get(field, {})
            if field=='kind' and old.get('value')=='ETF' and category!='fund': continue
            if (value.get('period',''),value['as_of']) >= (old.get('period',''),old.get('as_of','')):
                existing['fields'][field] = value
                existing['name'] = entry['name']
        # A company name/classification is not an EPS, valuation or ROE
        # observation. Do not count missing/unparseable financial fields as
        # successful updates; classification can still be retained.
        if any(field in entry['fields'] for field in expected.get(category,())):
            count += 1
    if entries:
        writes[key]=index
        put_many(writes)
    return count


def attach(data,documents=None):
    data.setdefault('kind','UNKNOWN')
    data.setdefault('warnings',[])
    symbol = data['symbol']; code,market = symbol.rsplit('.',1)
    read=get if documents is None else lambda key,default=None:documents.get(key,default)
    entry = read('fundamentals:index:'+market,{}).get(code,{})
    fields = dict(entry.get('fields',{}))
    pe=fields.get('pe',{})
    try:pe_current=0<=(local_now().date()-date.fromisoformat(pe['as_of'])).days<=14
    except (KeyError,TypeError,ValueError):pe_current=False
    if not pe_current:
        backup=read('eps:official:'+symbol,{}).get('valuation',{}).get('pe')
        if backup:fields['pe']=backup
    data['fundamentals_version'] = VERSION
    data['fundamental_details'] = fields
    if fields.get('kind'): data['kind'] = fields['kind']['value']
    if entry.get('name'): data['name'] = entry['name']
    today = local_now().date()
    for name in ('eps','pe'):
        data[name] = None
        record = fields.get(name)
        if record and 0 <= (today-date.fromisoformat(record['as_of'])).days <= (180 if name=='eps' else 14):
            data[name] = record['value']
    # ROE報表期間不明、年配息缺資料，仍維持None，不推估。
    missing = [label for key,label in [('eps','EPS'),('roe','可核對期間的ROE'),
               ('yield','近一年已發現金配息率')] if data.get(key) is None]
    if data['kind']=='ETF':
        attach_expense(data,read,market,code,today)
        missing=(['年度總費用率'] if data.get('expense_ratio_basis')!='annual_total_expense' else [])+['近一年已發現金配息率']
    data['warnings'] = [w for w in data.get('warnings',[]) if '此來源尚未整合' not in w]
    if data['kind']!='UNKNOWN':
        data['warnings']=[w for w in data['warnings'] if 'UNKNOWN' not in w]
    data['warnings'] = [w for w in data['warnings'] if not w.startswith('基本面尚缺：')]
    if missing: data['warnings'].append('基本面尚缺：'+'、'.join(missing)+'；缺項不判定符合。')
    return data


EXPENSE_KEY='etf:expense:TW'


def attach_expense(data,read,market,code,today):
    """投信投顧公會全年費用比率；只用最近兩個完整年度，過舊或未涵蓋即留白。"""
    for key in ('expense_ratio','expense_ratio_basis','expense_ratio_details'):data.pop(key,None)
    if market!='TW':return
    doc=read(EXPENSE_KEY,{}) or {}
    row=doc.get('rows',{}).get(code)
    year=doc.get('year')
    if not row or type(year) is not int or not today.year-2<=year<today.year:return
    pct=row.get('pct')
    if type(pct) not in (int,float) or not 0<=pct<100:return
    data['expense_ratio']=pct/100
    data['expense_ratio_basis']='annual_total_expense'
    data['expense_ratio_details']={'value_pct':pct,'year':year,'period_start':f'{year}-01-01',
        'period_end':f'{year}-12-31','source':doc.get('source_url',''),'basis':doc.get('basis',''),
        'fund_tax_id':row.get('tax_id'),'direct_pct':row.get('direct_pct'),'accounting_pct':row.get('accounting_pct')}
