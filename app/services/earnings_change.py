"""What changed this quarter: single-quarter income figures from MOPS cumulatives.

Idea adapted from Jakeschincariol/day-trader-skill (MIT) trader-analyst.
Rules (Codex review): single quarter = this cumulative minus the previous
cumulative of the same fiscal year (Q1 as reported); never across years;
margins are single-quarter ratios and changes are in percentage points;
trailing-four-quarter margin = sum of profit / sum of revenue; EPS growth is
not shown as a percentage when the base is zero or negative. Single-quarter
EPS from cumulative differences is an approximation (share counts change).
"""
from app.db import get_many
from app.providers.quarterly_financials import snapshot_key

AMOUNTS = ("revenue", "gross_profit", "operating_income", "net_income", "net_income_parent", "eps")


def _code_market(symbol):
    code, _, suffix = symbol.partition(".")
    return code, ("TWO" if suffix == "TWO" else "TW")


def _prev(year, q):
    return (year, q - 1) if q > 1 else (year - 1, 4)


def load(symbol, quarters=13, read=get_many, latest=None):
    """{(year, q): cumulative row} for one company, newest quarters available."""
    code, market = _code_market(symbol)
    if latest is None:
        from app.services.freshness import local_now
        from jobs.refresh_quarterly_financials import quarters as recent_quarters
        wanted = recent_quarters(local_now().date(), quarters)
    else:
        wanted, (y, q) = [], latest
        for _ in range(quarters):
            wanted.append((y, q))
            y, q = _prev(y, q)
    keys = {snapshot_key(market, y, f"{q:02d}"): (y, q) for y, q in wanted}
    docs = read(list(keys))
    out = {}
    for key, yq in keys.items():
        doc = docs.get(key) or {}
        if doc.get("quarantined"):
            continue  # failed the year-binding checks
        row = (doc.get("rows") or {}).get(code)
        if row:
            out[yq] = {**row, "_verified": bool(doc.get("year_verified"))}
    return out


def single_quarters(cumulative):
    """Derive single-quarter values; a quarter whose prior cumulative is missing stays None."""
    out = {}
    for (y, q), row in cumulative.items():
        prior = cumulative.get((y, q - 1)) if q > 1 else None
        # A derived quarter is only as trustworthy as every cumulative it came from.
        verified = row.get("_verified") is not False and (q == 1 or prior is None or prior.get("_verified") is not False)
        single = {"sector": row.get("sector"), "_verified": verified}
        for field in AMOUNTS:
            value = row.get(field)
            if q == 1:
                single[field] = value
            elif prior is None or value is None or prior.get(field) is None:
                single[field] = None
            else:
                single[field] = value - prior[field]
        out[(y, q)] = single
    return out


def _ratio(a, b):
    return a / b if a is not None and b not in (None, 0) and b > 0 else None


def margins(row):
    general = row.get("sector") == "general"
    return {"gross_margin": _ratio(row.get("gross_profit"), row.get("revenue")) if general else None,
            "operating_margin": _ratio(row.get("operating_income"), row.get("revenue")) if general else None,
            "net_margin": _ratio(row.get("net_income"), row.get("revenue")) if general else None}


def _growth(now, before):
    if now is None or before is None:
        return None
    if before > 0 and now < 0:
        return "轉虧"
    if before <= 0:
        return "轉盈" if before < 0 and now > 0 else None
    return (now - before) / before


def summary(symbol, cumulative):
    singles = single_quarters(cumulative)
    complete = [k for k in sorted(singles, reverse=True) if singles[k].get("eps") is not None]
    if not complete:
        return None
    y, q = complete[0]
    cur = singles[(y, q)]
    qoq_key, yoy_key = _prev(y, q), (y - 1, q)
    qoq, yoy = singles.get(qoq_key), singles.get(yoy_key)
    m_cur = margins(cur)
    result = {"symbol": symbol, "quarter": f"{y}Q{q}", "sector": cur.get("sector"),
              "revenue": cur.get("revenue"), "net_income": cur.get("net_income"), "eps": cur.get("eps"),
              "margins": m_cur, "eps_basis": "累計差推算" if q > 1 else "單季申報"}
    for label, other in (("qoq", qoq), ("yoy", yoy)):
        if not other:
            result[label] = None
            continue
        m_other = margins(other)
        result[label] = {
            "revenue": _growth(cur.get("revenue"), other.get("revenue")) if cur.get("sector") == "general" else None,
            "net_income": _growth(cur.get("net_income"), other.get("net_income")),
            "eps": _growth(cur.get("eps"), other.get("eps")),
            "margin_pp": {k: (m_cur[k] - m_other[k]) * 100 if m_cur[k] is not None and m_other[k] is not None
                          else None for k in m_cur},
        }
    used = [cur, qoq, yoy]
    last4 = [singles.get(k) for k in _last_n((y, q), 4)]
    if all(r and r.get("eps") is not None for r in last4):
        used += last4
        result["ttm_eps"] = sum(r["eps"] for r in last4)
        rev = [r.get("revenue") for r in last4]
        gp = [r.get("gross_profit") for r in last4]
        if cur.get("sector") == "general" and all(v is not None for v in rev + gp) and sum(rev) > 0:
            result["ttm_gross_margin"] = sum(gp) / sum(rev)
    result["unverified"] = any(r is not None and r.get("_verified") is False for r in used)
    return result


def _last_n(key, n):
    out = [key]
    while len(out) < n:
        out.append(_prev(*out[-1]))
    return out


def _pct(v):
    if v is None:
        return "—"
    if isinstance(v, str):
        return v
    return f"{v * 100:+.1f}%"


def _pp(v):
    return "—" if v is None else f"{v:+.1f}pp"


def _amount(thousand):
    return "—" if thousand is None else f"{thousand / 100000:,.2f} 億"


def format_summary(s, label=None):
    if not s:
        return None
    m = s["margins"]
    lines = [f"{label or s['symbol']}｜{s['quarter']} 單季財報",
             f"營收 {_amount(s['revenue'])}｜淨利 {_amount(s['net_income'])}｜EPS {s['eps']:.2f}（{s['eps_basis']}）"]
    if s["sector"] == "general":
        lines.append("毛利率 " + ("—" if m["gross_margin"] is None else f"{m['gross_margin'] * 100:.1f}%")
                     + "｜營益率 " + ("—" if m["operating_margin"] is None else f"{m['operating_margin'] * 100:.1f}%")
                     + "｜淨利率 " + ("—" if m["net_margin"] is None else f"{m['net_margin'] * 100:.1f}%"))
    for label, title in (("qoq", "季增"), ("yoy", "年增")):
        c = s.get(label)
        if not c:
            lines.append(f"{title}：缺前期資料")
            continue
        parts = [f"營收 {_pct(c['revenue'])}"] if s["sector"] == "general" else []
        parts += [f"淨利 {_pct(c['net_income'])}", f"EPS {_pct(c['eps'])}"]
        if s["sector"] == "general":
            parts.append(f"毛利率 {_pp(c['margin_pp']['gross_margin'])}")
        lines.append(f"{title}：" + "｜".join(parts))
    if "ttm_eps" in s:
        ttm = f"近四季 EPS {s['ttm_eps']:.2f}"
        if "ttm_gross_margin" in s:
            ttm += f"｜近四季毛利率 {s['ttm_gross_margin'] * 100:.1f}%"
        lines.append(ttm)
    if s.get("unverified"):
        lines.append("（部分季度尚未完成年度交叉驗證）")
    return "\n".join(lines)


def line_text(symbol, read=get_many):
    from app.services import assistant
    s = summary(symbol, load(symbol, read=read))
    if not s:
        return f"{assistant.display_symbol(symbol)} 尚無季度財報資料。"
    return format_summary(s, assistant.display_symbol(symbol))
