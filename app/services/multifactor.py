"""可重現的個人多因子規則；所有百分比欄位均使用百分點。"""
import copy,hashlib,json,math
from app.services.trading_calendar import calendar_snapshot
from datetime import date
from app.services.fiscal_year import window_end
from app.services.freshness import local_now

METRICS={'eps_latest':'最近完整年度EPS（報表幣別／股）','eps_avg':'多年平均年度EPS（報表幣別／股）',
 'yield_avg':'多年平均年度現金殖利率（%）','dividend_streak':'連續配發現金股利年數',
 'roe_avg':'多年平均年度ROE（%）','fcf_positive':'期間每年自由現金流為正',
 'fcf_coverage':'期間最低自由現金流／現金股利總額','revenue_cagr':'年度營收CAGR（%）',
 'price_ma20':'股價高於20日均線（%）','ma20_ma60':'20日高於60日均線（%）',
 'etf_yield':'ETF近一年已發配息率（%）','expense_pct':'ETF年度總費用率（%）','volatility':'年化波動（%）'}
ANNUAL={'eps_latest','eps_avg','yield_avg','dividend_streak','roe_avg','fcf_positive','fcf_coverage','revenue_cagr'}

def rule(metric,threshold,years=5,op='>',required=True,weight=10):
    return dict(metric=metric,threshold=threshold,years=years,op=op,required=required,weight=weight,enabled=True)

DEFAULT={'version':1,'missing_policy':'block','strong_score':85,'buy_score':65,'daily_cap':3,
 'notify_direction':'both','stock_rules':[rule('eps_latest',1,1),rule('eps_avg',2),
 rule('yield_avg',5),rule('dividend_streak',10,10, '>='),rule('roe_avg',15),
 rule('fcf_positive',1,5,'=='),rule('fcf_coverage',1,5,'>='),rule('revenue_cagr',5),
 rule('price_ma20',0,1,required=False),rule('ma20_ma60',0,1,required=False)],
 'etf_rules':[rule('etf_yield',3,1),rule('expense_pct',.5,1,'<'),
 rule('price_ma20',0,1,required=False),rule('ma20_ma60',0,1,required=False),
 rule('volatility',25,1,'<',required=False)]}

def validate(config):
    if not isinstance(config,dict):raise ValueError('設定須為物件')
    c=copy.deepcopy(config)
    if c.get('missing_policy') not in ('block','available'):raise ValueError('缺資料模式錯誤')
    if c.get('notify_direction') not in ('both','up'):raise ValueError('通知方向錯誤')
    for key in ('strong_score','buy_score'):
        if type(c.get(key)) not in (int,float) or not math.isfinite(c[key]):raise ValueError('分數必須為有限數值')
    if not 0<c['buy_score']<c['strong_score']<=100:raise ValueError('分級門檻須為0＜買＜強力買≤100')
    if type(c.get('daily_cap')) is not int or not 1<=c['daily_cap']<=10:raise ValueError('每日訊息上限為1至10')
    for key in ('stock_rules','etf_rules'):
        rules=c.get(key)
        if not isinstance(rules,list) or not 1<=len(rules)<=24:raise ValueError('每類須有1至24條規則')
        allowed=ANNUAL|{'price_ma20','ma20_ma60'} if key=='stock_rules' else set(METRICS)-ANNUAL
        for r in rules:
            if set(r)!= {'metric','threshold','years','op','required','weight','enabled'}:raise ValueError('規則欄位錯誤')
            if r['metric'] not in allowed or r['op'] not in ('>','>=','<','<=','=='):raise ValueError('不支援的因子或運算')
            if type(r['years']) is not int or not 1<=r['years']<=10:raise ValueError('期間為1至10年')
            for k in ('threshold','weight'):
                if type(r[k]) not in (int,float) or not math.isfinite(r[k]):raise ValueError('門檻與權重須為有限數值')
            if not 0<r['weight']<=100:raise ValueError('權重須大於0且不超過100')
            if type(r['enabled']) is not bool or type(r['required']) is not bool:raise ValueError('啟用與必要欄位須為布林值')
        if not any(r['enabled'] for r in rules):raise ValueError('每類至少啟用一條規則')
    return c

def settings_for(user):
    from app.db import get
    return get('strategy:'+user,copy.deepcopy(DEFAULT))
def save_settings(user,c):
    from app.db import put
    c=validate(c);put('strategy:'+user,c);return c

def config_hash(c):return hashlib.sha256(json.dumps(c,sort_keys=True).encode()).hexdigest()[:16]

ROW_META=('currency','period_start','period_end','source_url','provenance','as_of')


def _row_meta(row):
    """Year-level descriptors only; every value field is merged with its own source."""
    return {k:copy.deepcopy(row[k]) for k in ROW_META if k in row}


def annual_rows(user,symbol,documents=None):
    from app.db import get
    from app.providers.tpex_eps import PROVENANCE as TPEX_EPS_PROVENANCE
    read=get if documents is None else lambda k,d=None:documents.get(k,d)
    official={}
    if symbol.endswith(('.TW','.TWO')):
        code,market=symbol.rsplit('.',1)
        fields=read('fundamentals:index:'+market,{}).get(code,{}).get('fields',{})
        eps=fields.get('eps',{})
        if eps.get('period','').endswith('Q4'):
            official[eps['period'][:4]]={'eps':eps['value'],'source_url':eps['source'],'provenance':'official_Q4','as_of':eps.get('as_of','')}
    private=read('annual:'+user+':'+symbol,{})
    shared=read('annual:shared:'+symbol,{})
    rows=copy.deepcopy(shared.get('rows',{}))
    saved=read('eps:official:'+symbol,{}).get('rows',{})
    for snapshot in (saved,official):
        for year,row in snapshot.items():
            existing=rows.setdefault(year,{})
            if row.get('field_sources', {}).get('eps', {}).get('provenance') == TPEX_EPS_PROVENANCE and existing.get('eps') is not None:
                continue
            old_source=existing.get('field_sources',{}).get('eps',{})
            if row.get('as_of','')<old_source.get('as_of',existing.get('as_of','')) and existing.get('eps') is not None:continue
            if not existing:existing.update(copy.deepcopy(row))
            existing['eps']=row['eps']
            existing.setdefault('field_sources',{})['eps']=copy.deepcopy(row.get('field_sources',{}).get('eps',{
                'url':row.get('source_url',''),'as_of':row.get('as_of',''),'provenance':row.get('provenance','official_Q4')}))
            if 'notes' in existing:existing['notes']=[n for n in existing['notes'] if 'EPS未直接' not in n]
    # Official annual EPS/ROE for both markets. Per-field sources remain separate.
    financial=read('financial:official:'+symbol,{}).get('rows',{})
    for year,row in financial.items():
        current=rows.setdefault(year,{})
        for field in ('eps','roe_pct'):
            if field not in row:continue
            source=row.get('field_sources',{}).get(field,{})
            old=current.get('field_sources',{}).get(field,{})
            fallback = field == 'eps' and old.get('provenance') == TPEX_EPS_PROVENANCE
            if not fallback and current.get(field) is not None and source.get('as_of','')<old.get('as_of',''):continue
            if not current:current.update(_row_meta(row))
            current[field]=row[field]
            current.setdefault('field_sources',{})[field]=copy.deepcopy(source)
            if field=='eps' and 'notes' in current:current['notes']=[n for n in current['notes'] if 'EPS未直接' not in n]
        # MOPS all-market summaries: fill absent revenue / resolved cash
        # dividends only; existing and personal values keep priority.
        if _mops_yield_replaces(current,row):
            # Owner's choice (2026-12-14): a proven MOPS fiscal-year yield
            # replaces the unproven paid-in-year yield. Value, source and basis
            # move together; the old value is kept only as a whole-window
            # fallback (see value_for).
            current[PAID_YIELD]={'value':current['cash_yield_pct'],'yield_basis':current.pop('yield_basis')}
            current['cash_yield_pct']=row['cash_yield_pct']
            current.setdefault('field_sources',{})['cash_yield_pct']=copy.deepcopy(row['field_sources']['cash_yield_pct'])
        meta=row.get('field_sources',{}).get('cash_dividend_per_share',{})
        if (meta.get('basis')==FY_DIVIDEND and _finite(row.get('cash_dividend_per_share'))
                and current.get('cash_dividend_per_share') is not None and current.get('currency') in (None,'TWD')):
            # Kept beside a paid-in-year amount: the resolution itself (above all a zero) is news.
            current[RESOLVED_DIVIDEND]=row['cash_dividend_per_share']
        for field in ('revenue','cash_dividend_per_share','cash_yield_pct'):
            if field not in row or current.get(field) is not None or current.get('currency') not in (None,'TWD'):continue
            if not current:current.update(_row_meta(row))
            current[field]=row[field]
            current.setdefault('field_sources',{})[field]=copy.deepcopy(row.get('field_sources',{}).get(field,{}))
        # Free-cash-flow inputs only as a pair from one MOPS filing, and only
        # when neither is held already (never spliced with another source).
        pair=('operating_cash_flow','capital_expenditure')
        metas=[row.get('field_sources',{}).get(f,{}) for f in pair]
        if (all(type(row.get(f)) in (int,float) for f in pair) and all(current.get(f) is None for f in pair)
                and current.get('currency') in (None,'TWD')
                and metas[0].get('provenance')==metas[1].get('provenance')=='MOPS_bulk_tifrs'
                and metas[0].get('filing') and metas[0].get('filing')==metas[1].get('filing')):
            if not current:current.update(_row_meta(row))
            for f,meta in zip(pair,metas):
                current[f]=row[f]
                current.setdefault('field_sources',{})[f]=copy.deepcopy(meta)
    # Automatic paid-dividend backup fills absent fields only; personal values
    # retain priority, and a confirmed zero is never treated as missing.
    for year,row in read('cashflow:official:'+symbol,{}).get('rows',{}).items():
        current=rows.setdefault(year,{})
        if current.get('cash_dividends_paid') is not None or current.get('currency') not in (None,'TWD'):continue
        if not current:current.update({k:v for k,v in row.items() if k not in ('cash_dividends_paid','field_sources')})
        current['cash_dividends_paid']=row['cash_dividends_paid']
        current['cash_dividends_paid_basis']=row['cash_dividends_paid_basis']
        current.setdefault('field_sources',{})['cash_dividends_paid']=copy.deepcopy(row['field_sources']['cash_dividends_paid'])
    # MOPS XBRL archive (promoted after its audit against mopsfin): fills a still-absent year
    # only, after mopsfin; value, basis and source move together.
    from app.services.bulk_dividends import verified_paid
    for year,row in financial.items():
        value=verified_paid(row,year)
        if value is None:continue
        current=rows.setdefault(year,{})
        if current.get('cash_dividends_paid') is not None or current.get('currency') not in (None,'TWD'):continue
        if not current:current.update(_row_meta(row))
        current['cash_dividends_paid']=value
        current['cash_dividends_paid_basis']=row.get('cash_dividends_paid_basis','')
        current.setdefault('field_sources',{})['cash_dividends_paid']=copy.deepcopy(row['field_sources']['cash_dividends_paid'])
    for year,row in private.items():
        existing=rows.setdefault(year,{})
        sources={**existing.get('field_sources',{}),**row.get('field_sources',{})}
        for key in row:
            if key in ('eps','roe_pct','cash_yield_pct','cash_dividend_per_share','operating_cash_flow','capital_expenditure','cash_dividends_paid','revenue') and key not in row.get('field_sources',{}):
                sources[key]={'url':row.get('source_url',''),'as_of':row.get('as_of',''),'provenance':row.get('provenance','user_import')}
        if 'cash_yield_pct' in row:
            # A personal yield wins outright: no automatic fallback remains.
            existing.pop(PAID_YIELD,None)
            if 'yield_basis' not in row:
                # A replaced yield must not keep the basis label of the value it replaced.
                existing.pop('yield_basis',None)
        existing.update(row)
        existing['field_sources']=sources
    return rows

PAID_YIELD='cash_yield_pct_paid_year'
PAID_YIELD_BASIS='paid_calendar_year / unadjusted_year_end_close'
MOPS_YIELD_BASIS='resolved_fiscal_year_dividend / unadjusted_year_end_close'


def _yield_avg(selected):
    """(average, basis) of one yield window, or (None, reason).

    Paid-in-year and fiscal-year-resolved yields are different measures: a
    window mixing them is not averaged. Unlabelled values (personal imports)
    carry no basis and stay compatible with either, as before. When MOPS
    cannot cover the whole window, the replaced paid-year values are used
    only if they cover every year on their own."""
    vals=[r.get('cash_yield_pct') for r in selected]
    bases={_yield_basis(r) for r in selected}-{'unspecified'}
    if all(type(v) in (int,float) and math.isfinite(v) for v in vals) and len(bases)<=1:
        return sum(vals)/len(vals),(next(iter(bases)) if bases else 'unspecified')
    paid=[(r.get(PAID_YIELD) or {}).get('value') if PAID_YIELD in r
          else r.get('cash_yield_pct') if _yield_basis(r) in (PAID_YIELD_BASIS,'unspecified') else None for r in selected]
    if all(type(v) in (int,float) and math.isfinite(v) for v in paid):
        return sum(paid)/len(paid),PAID_YIELD_BASIS
    complete=all(type(v) in (int,float) and math.isfinite(v) for v in vals)
    return None,('mixed_basis' if complete else 'missing')


# Fields of one report become public together: once any of them is in, a metric that lacks its own
# field is missing data, never a reason to go back to the older, possibly better-looking window.
INCOME_FIELDS=('eps','roe_pct','revenue','net_income')
CASH_FLOW_FIELDS=('operating_cash_flow','capital_expenditure','cash_dividends_paid')
FY_DIVIDEND='resolved_cash_dividend_for_fiscal_year'
RESOLVED_DIVIDEND='resolved_dividend_per_share'   # the resolution when another source holds the main field


def _finite(v):return type(v) in (int,float) and math.isfinite(v)


def _dividend_state(row,metric):
    """(value, 'fiscal'|'paid'|'unspecified') of one year's dividend evidence; 'fiscal' = resolved."""
    if metric=='yield_avg':
        basis={MOPS_YIELD_BASIS:'fiscal',PAID_YIELD_BASIS:'paid'}.get(_yield_basis(row),'unspecified')
        return row.get('cash_yield_pct'),basis
    return _paid_or_resolved(row),'paid' if _resolved_dividend(row) is None else 'fiscal'


def latest_annual_year(rows,metric,years,today):
    """The newest fiscal year `metric` is judged on, for this company, on `today`.

    The previous calendar year as soon as the company's figures are in; until the publication
    deadline the year before it, with the whole window moved (never a skipped year inside)."""
    last=today.year-1;row=rows.get(str(last),{})
    if metric not in ('yield_avg','dividend_streak'):
        fields=CASH_FLOW_FIELDS if metric.startswith('fcf') else INCOME_FIELDS
        return window_end('financial',today,any(_finite(row.get(f)) for f in fields))
    value,basis=_dividend_state(row,metric)
    older=[rows.get(str(last-i),{}) for i in range(1,years+1)]
    if metric=='yield_avg':fiscal=_yield_avg(older)[1]!=PAID_YIELD_BASIS   # The definition the window really uses.
    else:fiscal=any(_dividend_state(r,metric)[1]=='fiscal' for r in older)
    # Cash paid in the year is known in January, long before that fiscal year's own dividend is
    # resolved, and it is mostly the dividend already counted for the year before. It must not
    # extend a fiscal-year window (double count, or a silent change of yield definition).
    # Once the dividend is resolved the year is public, even if its yield cannot be computed yet.
    if metric=='yield_avg' and not _finite(value):value,basis=row.get('cash_dividend_per_share'),'paid'
    # A year in which nothing at all was paid is bad news and never waits.
    nothing_paid=row.get('cash_dividends_paid')==0 or (metric=='dividend_streak' and value==0)
    published=nothing_paid or _resolved_dividend(row) is not None or (_finite(value) and not (basis=='paid' and fiscal))
    return window_end('dividend' if fiscal else 'financial',today,published)


def _resolved_dividend(row):
    """Cash dividend per share the company resolved for this fiscal year, or None."""
    if (row.get('field_sources') or {}).get('cash_dividend_per_share',{}).get('basis')==FY_DIVIDEND:
        value=row.get('cash_dividend_per_share')
    else:value=row.get(RESOLVED_DIVIDEND)
    return value if _finite(value) else None


def yield_window(rows,years,today):
    end=latest_annual_year(rows,'yield_avg',years,today)
    return _yield_avg([rows.get(str(end-i),{}) for i in range(years)])


def _mops_yield_replaces(current,row):
    """A complete MOPS yield proof replaces an unproven FinMind paid-year yield."""
    meta=(row.get('field_sources') or {}).get('cash_yield_pct') or {}
    value=row.get('cash_yield_pct')
    old=current.get('cash_yield_pct')
    return (type(value) in (int,float) and math.isfinite(value) and value>=0
            and meta.get('provenance')=='MOPS_bulk_yield' and meta.get('unit')=='PERCENT_POINTS'
            and str(meta.get('url','')).startswith('https://') and meta.get('price_date')
            and meta.get('price_source') and meta.get('yield_basis')==MOPS_YIELD_BASIS
            and meta.get('dividend_basis')=='resolved_cash_dividend_for_fiscal_year'
            and type(old) in (int,float) and current.get('yield_basis')==PAID_YIELD_BASIS
            and 'cash_yield_pct' not in (current.get('field_sources') or {})
            and current.get('currency') in (None,'TWD'))


YIELD_BASIS_LABELS={MOPS_YIELD_BASIS:'股利所屬年度（公開資訊觀測站）',PAID_YIELD_BASIS:'當年實發',
    'unspecified':'未標示（人工匯入）','mixed_basis':'口徑不一致','missing':'缺年度'}


def yield_basis_of(row):
    return _yield_basis(row) if type(row.get('cash_yield_pct')) in (int,float) else None


def _yield_basis(row):
    meta=(row.get('field_sources') or {}).get('cash_yield_pct') or {}
    return meta.get('yield_basis') or row.get('yield_basis') or 'unspecified'


def _fcf_pair_consistent(row):
    """OCF and capex of one year come from one MOPS filing, or neither does."""
    sources=row.get('field_sources') or {}
    metas=[sources.get(f) or {} for f in ('operating_cash_flow','capital_expenditure')]
    mops=[m.get('provenance')=='MOPS_bulk_tifrs' for m in metas]
    if not any(mops):return True
    return all(mops) and bool(metas[0].get('filing')) and metas[0].get('filing')==metas[1].get('filing')


def _paid_or_resolved(r):
    # A directly reported paid common-dividend total also proves a year
    # paid dividends. A declared dividend never qualifies as paid.
    # The per-share dividend keeps priority, except a MOPS fiscal-year
    # resolution (AGM/board-final, not yet a payment) yields to a
    # paid total reported for the same year. Resolved to pay nothing ends the
    # streak: cash paid in that year belongs to the year before.
    if _resolved_dividend(r)==0:return 0
    paid=r.get('cash_dividends_paid')
    basis=(r.get('field_sources') or {}).get('cash_dividend_per_share',{}).get('basis')
    if basis==FY_DIVIDEND and _finite(paid):
        return paid
    return r.get('cash_dividend_per_share',paid)


def _tidy(v):
    """Drop float noise, so growth of exactly 5% is not 5.000000000000004 and past a '> 5' rule."""
    return round(v,9)

def value_for(data,rows,metric,years,today,*,market_check=None):
    if metric in ANNUAL:
        end=latest_annual_year(rows,metric,years,today)
        needed=1 if metric=='eps_latest' else years+1 if metric=='revenue_cagr' else years
        selected=[rows.get(str(end-i),{}) for i in range(needed)]
        def series(key):
            vals=[r.get(key) for r in selected]
            return vals if all(type(v) in (int,float) and math.isfinite(v) for v in vals) else None
        if metric=='dividend_streak':
            vals=[_paid_or_resolved(r) for r in selected]
            if not all(type(v) in (int,float) and math.isfinite(v) for v in vals):vals=None
            return None if vals is None else sum(1 for _ in _positive_prefix(vals))
        key={'eps_latest':'eps','eps_avg':'eps','yield_avg':'cash_yield_pct','roe_avg':'roe_pct','revenue_cagr':'revenue'}.get(metric)
        if metric=='yield_avg':
            value=_yield_avg(selected)[0]
            return None if value is None else _tidy(value)
        if key:
            vals=series(key)
            if vals is None:return None
            if metric=='eps_latest':return vals[0]
            if metric=='revenue_cagr':
                return _tidy(((vals[0]/vals[-1])**(1/years)-1)*100) if vals[-1]>0 and vals[0]>=0 else None
            return _tidy(sum(vals)/len(vals))
        ocf=series('operating_cash_flow');capex=series('capital_expenditure')
        if ocf is None or capex is None:return None
        if not all(_fcf_pair_consistent(r) for r in selected):return None
        fcf=[a-b for a,b in zip(ocf,capex)]
        if metric=='fcf_positive':return int(all(v>0 for v in fcf))
        div=series('cash_dividends_paid')
        if div is None:return None
        # 無股利且FCF為正視為足以覆蓋，避免除以0；FCF非正仍不符合。
        return _tidy(min(a/b if b>0 else (1 if a>0 else 0) for a,b in zip(fcf,div)))
    if data.get('data_status')=='stale':return None
    if data.get('symbol','').endswith(('.TW','.TWO')):
        from app.services.freshness import market_usable
        if not (market_check or market_usable)(data,today):return None
        if metric in ('price_ma20','ma20_ma60','volatility') and data.get('adjustment_status')!='verified':return None
    else:
        try:
            age=(today-date.fromisoformat(data['date'])).days
            if not 0<=age<=7:return None
        except (ValueError,KeyError,TypeError):return None
    if metric=='price_ma20':
        a,b=data.get('adjusted_close'),data.get('ma20')
        return (a/b-1)*100 if a is not None and b is not None and b>0 else None
    if metric=='ma20_ma60':
        a,b=data.get('ma20'),data.get('ma60')
        return (a/b-1)*100 if a is not None and b is not None and b>0 else None
    # ETF指標只接受明確聲明期間的資料；舊Yahoo/官方公告殖利率不可替代。
    key={'etf_yield':'yield','expense_pct':'expense_ratio','volatility':'volatility'}[metric]
    expected='trailing_paid_365d' if metric=='etf_yield' else 'annual_total_expense'
    if metric!='volatility' and data.get(key+'_basis')!=expected:return None
    v=data.get(key)
    # 公會費用比率為兩位小數百分比；還原時去掉 /100*100 的浮點誤差，門檻相等才不會誤判。
    return round(v*100,4) if metric=='expense_pct' and v is not None else v

def _positive_prefix(values):
    for v in values:
        if v<=0:break
        yield v

def evaluate(data,c,rows=None,today=None,*,market_check=None):
    today=today or local_now().date(); rows=rows or {}
    kind=data.get('kind')
    if kind not in ('STOCK','ETF'):return {'grade':'資料不足','score':None,'coverage':0,'checks':[],'reason':'商品分類不明'}
    checks=[]
    ops={'>':lambda a,b:a>b,'>=':lambda a,b:a>=b,'<':lambda a,b:a<b,'<=':lambda a,b:a<=b,'==':lambda a,b:a==b}
    for r in c['stock_rules' if kind=='STOCK' else 'etf_rules']:
        if not r['enabled']:continue
        v=value_for(data,rows,r['metric'],r['years'],today,market_check=market_check)
        if v is not None and (not isinstance(v,(int,float)) or not math.isfinite(v)):v=None
        check={**r,'label':METRICS[r['metric']],'value':v,'passed':None if v is None else ops[r['op']](v,r['threshold'])}
        if r['metric'] in ANNUAL:check['through_year']=latest_annual_year(rows,r['metric'],r['years'],today)
        if r['metric']=='yield_avg' and kind=='STOCK':
            # Which yield definition the rating used, or why none was usable.
            check['basis']=yield_window(rows,r['years'],today)[1]
        checks.append(check)
    known=[r for r in checks if r['passed'] is not None]
    weight=sum(r['weight'] for r in checks);available=sum(r['weight'] for r in known)
    score=round(100*sum(r['weight'] for r in known if r['passed'])/available,2) if available else None
    missing=len(known)<len(checks)
    required_missing=any(r['required'] and r['passed'] is None for r in checks)
    from app.services.freshness import market_usable
    market_ok=(market_check or market_usable)(data,today)
    if not market_ok or required_missing or not known or (missing and c['missing_policy']=='block'):grade='資料不足'
    elif any(r['required'] and r['passed'] is False for r in checks):grade='觀望'
    elif score>=c['strong_score'] and not missing:grade='強力買'
    elif score>=c['buy_score']:grade='買'
    else:grade='觀望'
    reasons=[]
    if not market_ok:reasons.append('行情過舊或不完整，停止買入分級')
    if required_missing:reasons.append('必要條件缺資料')
    return {'grade':grade,'score':score,'coverage':round(100*available/weight,1) if weight else 0,
        'market_usable':market_ok,'required_missing':required_missing,
        'checks':checks,'config_hash':config_hash(c),'reason':'；'.join(reasons+['規則分級，非報酬預測；分數僅計已知資料，缺資料不補零'])}

@calendar_snapshot
def rated(data,user,config=None,documents=None):
    if documents is None:
        from app.db import get_many
        documents=get_many(_rating_keys([data],user))
        return rated(data,user,config or documents.get('strategy:'+user,copy.deepcopy(DEFAULT)),documents)
    from app.db import get
    read=get if documents is None else lambda k,d=None:documents.get(k,d)
    shared=(get('annual:shared:'+data['symbol'],{}) if documents is None else documents.get('annual:shared:'+data['symbol'],{}))
    data=copy.deepcopy(data)
    from app.services.freshness import mark_cached
    if 'cached_at' in data:data=mark_cached(data)
    if data['symbol'].endswith(('.TW','.TWO')):
        from app.providers.fundamentals import attach as official_attach
        data=official_attach(data,documents)
        if data.get('kind')=='UNKNOWN' and (read('eps:official:'+data['symbol'],{}).get('rows') or read('financial:official:'+data['symbol'],{}).get('rows')):
            data['kind']='STOCK'
            data['warnings']=[w for w in data.get('warnings',[]) if 'UNKNOWN' not in w]
        display=read('financial:official:'+data['symbol'],{}).get('company_display','')
        if display and data.get('name') in (None,data['symbol'],data['symbol'].split('.')[0]):data['name']=display.split(' ',1)[-1]
    rows=annual_rows(user,data['symbol'],documents)
    if data['symbol'].endswith(('.TW','.TWO')):
        # Rebuild from persisted raw periods after upgrades, without redownloading.
        from app.providers.trailing import taiwan_trailing,taiwan_eps_four_quarters
        from app.providers.annual_free import TW_DATASETS
        derived=taiwan_trailing(data['symbol'],{feed:read('annual:feed:'+data['symbol']+':'+feed,{}).get('records',[]) for feed in TW_DATASETS[:2]},local_now().date())
        quarterly=taiwan_eps_four_quarters(data['symbol'],read('annual:feed:'+data['symbol']+':'+TW_DATASETS[0],{}).get('records',[]),local_now().date()) if data.get('kind')=='STOCK' else None
        if quarterly:derived['eps_four_quarter_sum']=quarterly
        elif shared.get('trailing',{}).get('eps_four_quarter_sum'):
            shared=copy.deepcopy(shared);shared['trailing'].pop('eps_four_quarter_sum',None)
        if derived:
            shared=copy.deepcopy(shared)
            for key,value in derived.items():
                if value.get('period_end','')>=shared.get('trailing',{}).get(key,{}).get('period_end',''):
                    shared.setdefault('trailing',{})[key]=value
        from app.providers.trailing import reported_twelve_month_eps
        known_period=read('fundamentals:index:'+data['symbol'].rsplit('.',1)[1],{}).get(data['symbol'].split('.')[0],{}).get('fields',{}).get('eps',{}).get('period')
        reported=reported_twelve_month_eps(rows,shared.get('trailing',{}),known_period,local_now().date())
        if reported:
            shared=copy.deepcopy(shared)
            shared.setdefault('trailing',{}).setdefault('eps_ttm',reported)
    if data.get('kind') in ('STOCK','ETF'):
        from app.services.trailing_metrics import attach
        data=attach(data,shared,read('paid:shared:'+data['symbol'],{}),read('ttm:'+user+':'+data['symbol'],{}))
    from app.services.analysis import enrich
    data=enrich(data,read)
    rating=evaluate(data,config or settings_for(user),rows)
    from app.services.data_quality import report
    return {**data,'rating':rating,'data_quality':report(data,rows,rating,read),
            'annual_rows':rows,
            'annual_refresh':_annual_state(data['symbol'],documents),
            'annual_sources':[{'year':year,'source':r.get('source_url',''),'provenance':r.get('provenance','unknown'),
                'currency':r.get('currency',data.get('currency','未知')),'period_end':r.get('period_end',''),'field_sources':r.get('field_sources',{}),
                'notes':'；'.join(r.get('notes',[]))} for year,r in sorted(rows.items(),reverse=True)]}

def _annual_state(symbol,documents):
    from app.db import get
    read=get if documents is None else lambda k,d=None:documents.get(k,d)
    shared=read('annual:shared:'+symbol,{})
    return {k:shared[k] for k in ('updated_at','status','notes') if k in shared}

def _rating_keys(items,user):
    from app.providers.corporate_actions import state_keys
    keys=['strategy:'+user]+['annual:'+user+':'+d['symbol'] for d in items]
    keys+=['annual:shared:'+d['symbol'] for d in items]
    keys+=['cashflow:official:'+d['symbol'] for d in items if d['symbol'].endswith(('.TW','.TWO'))]
    keys+=['annual:feed:'+d['symbol']+':'+feed for d in items if d['symbol'].endswith(('.TW','.TWO')) for feed in ('TaiwanStockFinancialStatements','TaiwanStockBalanceSheet')]
    keys+=['paid:shared:'+d['symbol'] for d in items]+['ttm:'+user+':'+d['symbol'] for d in items]
    keys+=['eps:official:'+d['symbol'] for d in items]
    keys+=['financial:official:'+d['symbol'] for d in items]
    keys+=['annual:query_result:'+d['symbol'] for d in items]
    markets={d['symbol'].rsplit('.',1)[-1] for d in items if d['symbol'].endswith(('.TW','.TWO'))}
    keys+=['fundamentals:index:'+market for market in sorted(markets)]+['annual:source:finmind','annual:source:sec','annual:source:mopsfin']
    if 'TW' in markets:
        from app.providers.fundamentals import EXPENSE_KEY
        keys.append(EXPENSE_KEY)
    keys+=[k for d in items if d['symbol'].endswith(('.TW','.TWO')) for k in state_keys(d['symbol'])]
    return list(dict.fromkeys(keys))


@calendar_snapshot
def rated_many(items,user,config=None):
    """Rate items with one read per 80 keys; config pins the strategy used
    (callers that also hash or store it must rate with the same copy)."""
    from app.db import get_many
    keys=_rating_keys(items,user)
    # 30 candidates + private/shared rows exceed the database's 80-key bound.
    documents={}
    for offset in range(0,len(keys),80):documents.update(get_many(keys[offset:offset+80]))
    c=config if config is not None else documents.get('strategy:'+user,copy.deepcopy(DEFAULT))
    return [rated(d,user,c,documents) for d in items]


def rated_report(report,user):
    items=rated_many(report.get('candidates',[])[:30],user)
    return {**report,'ratings':items,
        'income':[f"{d['symbol']} {d['name']}｜{d['date']}" for d in items if d['rating']['grade'] in ('買','強力買')],
        'swing':[f"{d['symbol']} {d['name']}｜{d['date']}" for d in items if d.get('swing',{}).get('matched')]}

