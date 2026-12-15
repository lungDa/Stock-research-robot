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


def _target_day_quotes(quotes, symbols, user, target_date, snapshots, deadline):
    """Replace cached quotes that are not dated target_date with the same
    target-day market snapshot rows the Top 10 report ranks (stocks only).

    The cached quote moves to the next session during trading hours, so the
    11:30 report (previous session) and the 19:30 report (before the evening
    refresh) would otherwise drop most of the watchlist as stale."""
    from app.services.market_recommendations import collect
    by_symbol={q['symbol']:q for q in quotes}
    wanted=[s for s in symbols if (by_symbol.get(s) or {}).get('date')!=target_date]
    if not wanted:return quotes,0
    items,_=collect(wanted,snapshots,target_date,user,deadline)
    for data,_rows in items:
        if data.get('adjustment_status')!='verified':
            data=_with_month_history(data,target_date)
        by_symbol[data['symbol']]=data
    return [by_symbol[s] for s in symbols if s in by_symbol],len(items)


def _with_month_history(data, target_date):
    """Rebuild daily technicals from the official monthly caches.

    Uses rows up to target_date. When the monthly cache ends at the session
    just before target_date, the target-day official close (already in data)
    is appended; any other gap leaves the quote unchanged (no MA)."""
    from datetime import date
    from app.db import get_many
    from jobs.refresh_history import months
    from app.providers.taiwan_official import build_result
    from app.providers.corporate_actions import attach
    from app.services.market_recommendations import target_day
    symbol=data['symbol'];code,market=symbol.rsplit('.',1)
    try:
        day=date.fromisoformat(target_date)
        keys=[f'official:month:{market}:{code}:{first:%Y%m}' for first in months(day)]
        records=get_many(keys)
        if any(not records.get(k) for k in keys):return data
        rows={r['date']:r for k in keys for r in records[k].get('data',[]) if r.get('date','')<=target_date}
        if not rows:return data
        last=max(rows)
        close=data.get('price')
        if last==target_date:
            if rows[last].get('close')!=close:return data
        elif last==str(target_day(day,'morning')):
            rows[target_date]={'date':target_date,'close':close,'volume':None}
        else:
            return data
        rebuilt=build_result(symbol,sorted(rows.values(),key=lambda r:r['date']),data,[])
    except (ValueError,TypeError,KeyError,RuntimeError):
        return data
    candidate={**data,**{k:rebuilt[k] for k in ('ma20','ma60','history')},'technical_history_incomplete':False}
    from app.db import get
    return attach(candidate,get)


def refresh_cached(user, target_date=None, *, snapshots=None, deadline=None):
    """Bounded personal watchlist report. Reads DB caches, never calls providers.

    snapshots: optional target-day market snapshots (jobs.recommend) used for
    stocks whose cached quote is not dated target_date."""
    import time
    from app.services.watchlist import watches
    from app.services.research import quotes_for
    from app.services.multifactor import rated_many, ANNUAL
    from app.services.freshness import local_now, market_usable
    symbols=[s for s in watches(user) if s.endswith(('.TW','.TWO'))][:30]
    cached=quotes_for(symbols)
    rebuilt=0
    if target_date and snapshots is not None:
        cached,rebuilt=_target_day_quotes(cached,symbols,user,target_date,snapshots,
                                          deadline if deadline is not None else time.monotonic()+120)
    quotes=rated_many(cached,user)
    rows=[]
    skipped={'missing_quote':len(symbols)-len(quotes),'stale_quote':0,'rebuilt_from_snapshot':rebuilt,
             'missing_fundamentals':0,'missing_daily_conditions':0}
    dates=[]
    # Counts of fixed reason phrases only; never symbols or account data.
    reasons={'adjustment':{},'missing_metric':{}}
    def bump(group,key):
        reasons[group][key]=reasons[group].get(key,0)+1
    from app.db import get_many
    from app.day_trader import intraday as minute
    minute_keys=[minute.summary_key(q.get('date'),q['symbol']) for q in quotes]
    minute_docs={}
    for offset in range(0,len(minute_keys),80):minute_docs.update(get_many(minute_keys[offset:offset+80]))
    minute_found=0
    skipped['missing_minute_bars']=skipped['unverified_minute_bars']=0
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
        session=minute_docs.get(minute.summary_key(quote['date'],quote['symbol']))
        minute_found+=int(bool(session))
        intraday_ok=bool(session) and minute.verified(session,quote['date'],quote.get('price'))
        intraday_score=minute.score(session)[0] if intraday_ok else None
        skipped['missing_minute_bars']+=int(not session)
        skipped['unverified_minute_bars']+=int(bool(session) and not intraday_ok)
        rows.append({'symbol':quote['symbol'],'name':quote.get('name',quote['symbol']),
                     'fundamental_score':fundamental,'technical_score':technical,
                     'fundamental_complete':fundamental is not None,'technical_complete':technical is not None,
                     'intraday_verified':intraday_ok,'intraday_score':intraday_score,
                     'signal':(quote.get('rating') or {}).get('grade','資料不足')})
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
                                 'intraday':'需要該交易日已核對收盤價的元大1分K。'},
                  # No minute summary stored at all = feed not delivered yet;
                  # summaries that fail verification = ordinary data gap.
                  mode_status={'intraday':'awaiting_minute_feed'} if rows and not minute_found else {})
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
