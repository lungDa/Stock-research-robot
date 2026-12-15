"""Opt-in four-mode research reports; no invented ranking scores."""
from app.db import get, put
from app.day_trader.ranking import rank_four_modes, LABELS, AWAITING_MINUTE_FEED, empty_reason

def preferences(user):
    return get("four_rankings:preferences:"+user, {"enabled":False})

def set_enabled(user, enabled):
    if type(enabled) is not bool:raise ValueError("enabled must be boolean")
    state={"enabled":enabled}
    put("four_rankings:preferences:"+user,state)
    return state

def latest(user):
    return get("four_rankings:latest:"+user,{})

def build_report(user, rows, as_of):
    """Call only with verified scores; intraday rows also need verified minute data."""
    result=rank_four_modes(rows)
    result["as_of"]=as_of
    put("four_rankings:latest:"+user,result)
    return result


def _component(checks):
    """Use only complete, explicitly evaluated conditions; no missing-as-zero."""
    if not checks or any(type(c.get('passed')) is not bool for c in checks):
        return None
    from math import isfinite
    weights=[c.get('weight') for c in checks]
    if any(type(w) not in (int,float) or not isfinite(w) or w<=0 for w in weights):
        return None
    return 100*sum(c['weight'] for c in checks if c['passed'])/sum(weights)


def refresh_cached(user, target_date=None):
    """Bounded personal watchlist report. Reads DB caches, never calls providers."""
    from app.services.watchlist import watches
    from app.services.research import quotes_for
    from app.services.multifactor import rated_many, ANNUAL
    from app.services.freshness import local_now, market_usable
    symbols=[s for s in watches(user) if s.endswith(('.TW','.TWO'))][:30]
    quotes=rated_many(quotes_for(symbols),user)
    rows=[]
    skipped={'missing_quote':len(symbols)-len(quotes),'stale_quote':0,
             'missing_fundamentals':0,'missing_daily_conditions':0}
    dates=[]
    # Counts of fixed reason phrases only; never symbols or account data.
    reasons={'adjustment':{},'missing_metric':{}}
    def bump(group,key):
        reasons[group][key]=reasons[group].get(key,0)+1
    for quote in quotes:
        if not market_usable(quote) or (target_date and quote.get('date')!=target_date):
            skipped['stale_quote']+=1
            continue
        checks=(quote.get('rating') or {}).get('checks') or []
        fundamental=_component([c for c in checks if c.get('metric') in ANNUAL|{'etf_yield','expense_pct'}])
        technical=_component([c for c in checks if c.get('metric') in {'price_ma20','ma20_ma60','volatility'}])
        if technical is None:
            bump('adjustment',str(quote.get('adjustment_status'))+':'+str(quote.get('adjustment_reason') or '')[:40])
        for c in checks:
            if type(c.get('passed')) is not bool:bump('missing_metric',str(c.get('metric')))
        skipped['missing_fundamentals']+=int(fundamental is None)
        skipped['missing_daily_conditions']+=int(technical is None)
        rows.append({'symbol':quote['symbol'],'name':quote.get('name',quote['symbol']),
                     'fundamental_score':fundamental,'technical_score':technical,
                     'fundamental_complete':fundamental is not None,'technical_complete':technical is not None,
                     'intraday_verified':False,'signal':(quote.get('rating') or {}).get('grade','資料不足')})
        dates.append(quote['date'])
    report=rank_four_modes(rows)
    report.update(as_of=target_date or (min(dates) if dates else None),
                  generated_at=local_now().isoformat(),scope='personal_watchlist',
                  scope_label='個人追蹤清單（最多30檔台股）；非全市場排名',
                  symbols_checked=len(symbols),skipped=skipped,missing_reasons=reasons,
                  score_basis='依個人已啟用條件的權重計算通過率；未通過條件仍可列入研究排序，並非買入建議。',
                  mode_messages={'combined':'需要完整基本面與日線條件。',
                                 'long_term':'需要完整基本面條件。',
                                 'swing':'需要完整日線條件。',
                                 'intraday':'尚未接入並驗證分鐘行情，暫不產生當沖排名。'},
                  mode_status={'intraday':'awaiting_minute_feed'} if not any(
                      r['intraday_verified'] for r in rows) else {})
    put('four_rankings:latest:'+user,report)
    return report

def summary(report):
    if not report or not report.get("as_of"):return None
    lines = ["股海燈塔｜四模式研究排名", "行情日 " + str(report["as_of"])]
    if report.get("scope") == "personal_watchlist":
        lines.append("僅個人追蹤清單，非全市場。")
    elif report.get("scope_label"):
        lines.append(report["scope_label"])
    missing = []
    awaiting = []
    for mode, label in LABELS.items():
        rows = report.get("rankings", {}).get(mode, [])
        if rows:
            lines.append(label + "：" + "、".join(row['symbol'] for row in rows[:10]))
        elif empty_reason(report, mode) == AWAITING_MINUTE_FEED:
            awaiting.append(label)
        else:
            missing.append(label)
    if missing:
        lines.append('、'.join(missing) + '：資料不足，暫不排名。')
    if awaiting:
        lines.append('、'.join(awaiting) + '：' + AWAITING_MINUTE_FEED + '。')
    text="\n".join(lines)
    if len(text)>4900:raise ValueError("LINE message too long")
    return text
