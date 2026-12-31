"""Bounded shadow audit of existing financial documents; no provider calls."""
import math
from app.agents.audit_policy import annual_reference, origin, provenance, rank_repairs
from app.services.v26_coverage_adapter import CODE, PREFIXES, FIELDS, from_documents, _record
from jobs.v26_six_factor_coverage import field_ends, valid_record
from app.services.data_queue import prioritize_missing

def audit(symbols, documents, *, now, requests=None):
    # Same fiscal windows as the coverage audit (per-factor publication deadlines, Taipei date).
    from app.services.freshness import TAIPEI
    day=now.astimezone(TAIPEI).date() if now.tzinfo else now.date()
    ends=field_ends(day)
    low,high=min(ends.values())-9,max(ends.values())  # ten dividend years is the longest window
    if not isinstance(symbols,(list,tuple)) or not 1<=len(symbols)<=20 or any(not isinstance(s,str) or not CODE.fullmatch(s) for s in symbols):
        raise ValueError("invalid symbols")
    if now.tzinfo is None:
        raise ValueError("timezone required")
    rows=[]
    priorities=[]
    for symbol in sorted(set(symbols)):
        docs={}
        stale=unknown=present=0
        conflicts=[]
        invalid=[]
        observations={}
        for prefix in PREFIXES:
            key=prefix+symbol
            doc=documents.get(key)
            if not isinstance(doc,dict) or not isinstance(doc.get("rows"),dict):
                unknown+=1
                continue
            present+=1
            stamp=doc.get("at")
            if type(stamp) not in (int,float) or not math.isfinite(stamp) or not 0<=now.timestamp()-stamp:
                unknown+=1
            elif now.timestamp()-stamp>(30 if prefix=="annual:shared:" else 90)*86400:
                stale+=1
            clean={}
            for year,row in doc["rows"].items():
                if not isinstance(year,str) or not year.isdigit() or len(year)!=4 or not low<=int(year)<=high or not isinstance(row,dict):
                    continue
                clean[year]=dict(row)
                for field in FIELDS:
                    value=row.get(field)
                    if value is not None and (type(value) not in (int,float) or not math.isfinite(value) or (field in ("cash_yield_pct","cash_dividend_years") and value<0)):
                        invalid.append((field,year))
                        clean[year].pop(field,None)
                        continue
                    rec=_record(clean[year],field,int(year))
                    if rec and valid_record(rec,int(year),field):
                        # Compare only matching periods, units and calculation bases.
                        basis=tuple(str(rec.get(k)) for k in ("unit","period_end","cashflow_basis","price_date","dividend_basis","price_source"))
                        if rec.get("unit") and rec.get("period_end")==year+"-12-31":
                            observations.setdefault((field,year,basis),[]).append((rec["value"],provenance(clean[year],field,rec)))
            docs[key]={"rows":clean}
        independent=[]
        same_filing=[]
        unresolved=[]
        for (field,year,basis),values in observations.items():
            for i,(v,o) in enumerate(values):
                for w,p in values[i+1:]:
                    if not math.isclose(v,w,rel_tol=0.01,abs_tol=0.01):
                        conflicts.append((field,year))
                        if o[1] and o[1]==p[1]:
                            same_filing.append((field,year))
                        else:
                            unresolved.append((field,year))
                            if o[0] and p[0] and o[0]!=p[0]:
                                independent.append((field,year))
        result=from_documents(symbol,docs,today=day)
        missing=result["expected_items"]-result["complete_items"]
        issues=len(set(conflicts+invalid))
        score=round(100*result["coverage_ratio"]*max(0,1-issues/result["expected_items"])*max(0,1-(stale+unknown-(len(PREFIXES)-present))/max(1,present)),2)
        rows.append({"symbol":symbol,"complete_items":result["complete_items"],"expected_items":result["expected_items"],"missing_years":result["missing_years"],"stale_sources":stale,"unknown_sources":unknown,"conflicts":sorted(set(conflicts)),"distinct_origin_conflicts":sorted(set(independent)),"same_filing_conflicts":sorted(set(same_filing)),"unresolved_provenance_conflicts":sorted(set(unresolved)),"invalid":sorted(set(invalid)),"quality_score":score})
        if missing or issues or stale or unknown:
            priorities.append({"symbol":symbol,"missing_fields":missing,"requested_at":(requests or {}).get(symbol,{}).get("requested_at",now.timestamp())})
    ordered=rank_repairs(priorities,rows,now)
    return {"mode":"shadow","verified":False,"scope":"requested_symbols_only","rows":rows,"repair_priority":ordered}

class DataAuditor:
    def audit(self, symbols, documents, *, now, requests=None):
        return audit(symbols, documents, now=now, requests=requests)
