"""Four independent research rankings; never places trades.

Input must contain independently validated fundamental/technical scores and
their data coverage. Missing scores are excluded rather than silently filled.
"""
from math import isfinite

WEIGHTS={
    "combined":(0.50,0.50),
    "long_term":(0.85,0.15),
    "swing":(0.40,0.60),
    "intraday":(0.10,0.90),
}
LABELS={"combined":"綜合","long_term":"長期","swing":"波段","intraday":"當沖"}

AWAITING_MINUTE_FEED = '待接分鐘行情'

def empty_reason(report, mode):
    """Label for a mode with no rows: missing data, or no minute feed connected yet."""
    status = (report.get('mode_status') or {}).get(mode)
    return AWAITING_MINUTE_FEED if status == 'awaiting_minute_feed' else '資料不足'

def _score(value):
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not isfinite(value) or not 0<=value<=100:
        return None
    return float(value)

def rank_four_modes(rows, *, top_n=10):
    if type(top_n) is not int or not 1<=top_n<=100:raise ValueError("top_n must be 1..100")
    result={name:[] for name in WEIGHTS}
    seen=set()
    for row in rows:
        symbol=row.get("symbol")
        if not isinstance(symbol,str) or not symbol or symbol in seen:
            raise ValueError("missing or duplicate symbol")
        seen.add(symbol)
        f=_score(row.get("fundamental_score"))
        t=_score(row.get("technical_score"))
        fundamental_ok=row.get("fundamental_complete") is True and f is not None
        technical_ok=row.get("technical_complete") is True and t is not None
        intraday=_score(row.get("intraday_score")) if row.get("intraday_verified") is True else None
        if row.get("data_stale") is True:continue
        for mode,(wf,wt) in WEIGHTS.items():
            # Swing holds for days to weeks, so verified daily technical
            # conditions are enough. Intraday uses only the score built from
            # verified 1-minute bars of the session (intraday_score).
            # Long-term requires complete fundamentals; combined requires both.
            eligible=(fundamental_ok and technical_ok) if mode=="combined" else (
                fundamental_ok if mode=="long_term" else
                technical_ok if mode=="swing" else
                intraday is not None)
            if not eligible:continue
            if mode=="long_term":
                score=f if not technical_ok else wf*f+wt*t
            elif mode=="swing":
                score=t if not fundamental_ok else wf*f+wt*t
            elif mode=="intraday":
                score=intraday if not fundamental_ok else wf*f+wt*intraday
            else:
                score=wf*f+wt*t
            result[mode].append({"symbol":symbol,"name":row.get("name",symbol),
                "score":round(score,2),"fundamental_score":f if fundamental_ok else None,
                "technical_score":t if technical_ok else None,
                **({"intraday_score":intraday} if mode=="intraday" else {}),
                "signal":row.get("signal","NO_SIGNAL"),
                "research_only":True,"tradable":False})
    for mode in result:
        result[mode].sort(key=lambda x:(-x["score"],x["symbol"]))
        result[mode]=result[mode][:top_n]
    return {"rankings":result,"labels":LABELS,"top_n":top_n,
            "research_only":True,"execution_enabled":False,
            "note":"綜合需完整基本面與日線條件；長期以基本面為主；波段以已驗證日線條件為主；當沖以已核驗的前一交易時段1分K條件為主。研究排名並非投資建議。"}
