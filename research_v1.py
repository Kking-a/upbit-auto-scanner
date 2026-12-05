"""Independent paper-only research; no orders, no Telegram messages."""
import json, math, time
from pathlib import Path
from datetime import datetime, timezone

ROOT=Path("research")
STATE=ROOT/"state.json"
HORIZONS=(5,15,30,60,1440,2880)
FEE=.0005
VERSION="research-v1"
EXCLUDED_MARKETS=frozenset({"KRW-BTT","KRW-THETA","KRW-SNT"})
STABLE={"KRW-USDT","KRW-USDC","KRW-RLUSD","KRW-DAI","KRW-USDS"}
def net(a,b):
    return b*(1-FEE)/(a*(1+FEE))-1
def read_state():
    if not STATE.exists(): return {"version":VERSION,"active":{},"seen":{},"offset":0}
    return json.loads(STATE.read_text())
def append(kind, rows, now):
    if not rows: return
    stamp=datetime.fromtimestamp(now,timezone.utc).strftime("%Y%m%d-%H")
    with (ROOT/f"{kind}-{stamp}.jsonl").open("a",encoding="utf-8") as out:
        for row in rows:
            out.write(json.dumps(row,ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n")
def start(v, charts, now, ctx):
    ROOT.mkdir(exist_ok=True)
    s=read_state()
    charts={m:r for m,r in charts.items() if m not in EXCLUDED_MARKETS}
    archive=s.setdefault("excluded_archive",{})
    for key,p in list(s["active"].items()):
        if p["m"] in EXCLUDED_MARKETS:
            archive[key]=dict(p,excluded_at=now,exclusion_reason="user exclusion; no simulated exit")
            del s["active"][key]
    raw=v.orderbooks(list(charts))
    quotes={}
    for m,b in raw.items():
        try:
            a,d,spread,*_=v.bookinfo(b)
            if math.isfinite(a) and math.isfinite(d) and 0<d<=a:
                quotes[m]={"ask":a,"bid":d,"spread":spread,"at":float(b["timestamp"])/1000}
        except Exception: pass
    # All eligible market chart snapshots, including precheck failures.
    rows=[]
    for m,(r,why) in charts.items():
        b=quotes.get(m)
        rows.append([m,why,r,b])
    append("universe",[{"at":now,"regime":ctx["regime"],"trends":ctx.get("trends",{}),
        "columns":["market","precheck_rejection","chart","quote"],"rows":rows}],now)
    return s,quotes

def profile(r,f,b,ctx,pre,lev,usable):
    if not (r and f and b and usable(f)) or r["m"] in EXCLUDED_MARKETS: return []
    # Stablecoins and market regime are recorded, not silently excluded from research.
    a=(r["cash"]>=1_000_000 and r["ratio"]>=.8 and -.03<=r["change"]<=.05
       and f["buy"]>=.50 and b["spread"]<=.008)
    base=not pre and lev is not None
    strict=(base and r["ratio"]>=2 and f["buy"]>=.70 and r["rising"] and r["obv"]>0
        and f["repeat"]>=2 and not f["partial"] and b["spread"]<=.002
        and ctx["regime"] in ("상승","혼조") and r["m"] not in STABLE)
    return [p for p,ok in (("A_relaxed",a),("B_original_signal",base),("C_strict",strict)) if ok]

# Experimental entry filters: label the SAME B_original_signal entry, never create
# another trade or change production recommendations. Outcomes inherit these labels.
def entry_risk_experiment(r,f,b,ctx,now):
    m=r["m"]
    market_reasons=[]
    if ctx.get("regime") not in ("상승","혼조"):
        market_reasons.append("market_down_or_unknown")
    for major in ("KRW-BTC","KRW-ETH"):
        t=ctx.get("trends",{}).get(major)
        if not isinstance(t,(list,tuple)) or len(t)<3 or not all(isinstance(x,(int,float)) and math.isfinite(x) for x in t[:3]):
            market_reasons.append(major+":missing_trend")
        elif t[0]<=-.005 or t[1]<=-.01 or t[2]<=-.025:
            market_reasons.append(major+":downside_momentum")
    quality_reasons=[]
    age=now-b.get("at",0)
    if not 0<=age<=45: quality_reasons.append("stale_quote")
    if m in STABLE: quality_reasons.append("stablecoin_separate")
    if b["spread"]>.002: quality_reasons.append("wide_spread")
    if f.get("buy",0)<.60 or f.get("net",0)<=0 or f.get("partial",True):
        quality_reasons.append("weak_or_partial_flow")
    return {"version":"entry-risk-v1","market_pass":not market_reasons,
        "quality_pass":not quality_reasons,"combined_pass":not (market_reasons or quality_reasons),
        "market_reasons":market_reasons,"quality_reasons":quality_reasons,
        "quote_age_seconds":age,"stable":m in STABLE}

def test_entry_risk_experiment():
    r={"m":"KRW-TEST"}
    f={"buy":.7,"net":.4,"partial":False}
    b={"at":100,"spread":.001}
    ctx={"regime":"혼조","trends":{"KRW-BTC":[0,0,0],"KRW-ETH":[0,0,0]}}
    assert entry_risk_experiment(r,f,b,ctx,101)["combined_pass"]
    bad=dict(ctx,trends=dict(ctx["trends"],**{"KRW-BTC":[-.006,0,0]}))
    assert not entry_risk_experiment(r,f,b,bad,101)["market_pass"]
    assert not entry_risk_experiment(r,f,b,{"regime":"혼조"},101)["market_pass"]
    assert not entry_risk_experiment(r,f,b,ctx,146)["quality_pass"]
    assert not entry_risk_experiment({"m":"KRW-USDT"},f,b,ctx,101)["quality_pass"]
    assert not entry_risk_experiment(r,dict(f,buy=.4),b,ctx,101)["quality_pass"]


# Independent event study: no entry filter, no recommendation, no extra API requests.
# Returns are quote midpoint movements, not executable fills. Overlapping windows are not independent.
SHOCK_HORIZONS={5:150,15:240,30:300,60:300}
def shock_study(s,quotes,charts,observations,ctx,now,usable):
    # Keep the rolling observation cache separate from the main paper ledger.
    cache=ROOT/"shock_history.json"
    history=json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else s.pop("shock_history",{})
    events=[]; counts={}
    for m,(r,pre) in charts.items():
        if m in EXCLUDED_MARKETS or m in STABLE: continue
        obs=observations.get(m)
        f,ob,lev,why=obs if obs else (None,None,None,None)
        q=quotes.get(m)
        if ob and (not q or ob.get("at",0)>=q["at"]): q=ob
        if not q: continue
        at=q.get("at",0); bid=q.get("bid",0); ask=q.get("ask",0)
        if not (0<=now-at<=600 and 0<bid<=ask and math.isfinite(bid) and math.isfinite(ask)): continue
        mid=(bid+ask)/2
        # Store information as known at baseline, before the subsequent price move.
        state=("qualified" if lev is not None and not pre else
            "chart_rejected" if pre else "assessment_rejected" if obs and why else "not_assessed")
        current={"at":at,"mid":mid,"ask":ask,"bid":bid,"spread":q.get("spread"),
            "chart":{k:r.get(k) for k in ("ratio","cash","change","obv","rising","range4","real","vwap","support","px")} if r else None,
            "precheck":pre,"assessment":why,"signal_state":state,
            "flow":f,"flow_usable":bool(usable(f)),"regime":ctx["regime"],"trends":ctx.get("trends",{})}
        prior=[p for p in history.get(m,[]) if 0<at-p["at"]<=3900]
        if history.get(m) and at<=history[m][-1]["at"]: continue
        for h,tolerance in SHOCK_HORIZONS.items():
            target=at-h*60
            valid=[p for p in prior if abs(p["at"]-target)<=tolerance]
            if not valid: continue
            base=min(valid,key=lambda p:abs(p["at"]-target))
            move=mid/base["mid"]-1
            group=str(h)+":"+base["signal_state"]
            n=counts.setdefault(group,{"observed":0,"up3":0,"up5":0,"down3":0,"down5":0})
            n["observed"]+=1
            for key,hit in (("up3",move>=.03),("up5",move>=.05),("down3",move<=-.03),("down5",move<=-.05)):
                n[key]+=int(hit)
            if abs(move)>=.03:
                events.append({"m":m,"at":at,"horizon_minutes":h,"actual_minutes":(at-base["at"])/60,
                    "move_mid":move,"net_ask_to_bid":net(base["ask"],bid),
                    "baseline":base,"current":current,
                    "classification":"up" if move>0 else "down"})
        history[m]=(prior+[current])[-20:]
    for m in list(history):
        if m in EXCLUDED_MARKETS or not history[m] or now-history[m][-1]["at"]>3900: del history[m]
    tmp=cache.with_suffix(".tmp")
    tmp.write_text(json.dumps(history,ensure_ascii=False,allow_nan=False,separators=(",",":")),encoding="utf-8")
    tmp.replace(cache)
    append("shock-events",events,now)
    append("shock-coverage",[{"at":now,"version":"shock-v1","counts":counts,
        "note":"overlapping quote observations, not independent trades; absent horizon not counted"}],now)

def sample(s,quotes,charts,existing,ctx,v,flow_sample,assess,usable):
    # Reuse existing flow observations; rotate 16 rejected/unselected markets per run.
    candidates=sorted(set(charts)-set(existing)-EXCLUDED_MARKETS)
    offset=int(s.get("offset",0))%max(1,len(candidates))
    extra=(candidates[offset:]+candidates[:offset])[:16]
    s["offset"]=(offset+len(extra))%max(1,len(candidates))
    observations={m:r for m,r in existing.items() if m not in EXCLUDED_MARKETS}
    for m in extra:
        r,pre=charts[m]
        if not r: continue
        try:
            f=flow_sample(m,v.utcnow())
            rb=v.orderbooks([m])[m]; a,d,spread,*_=v.bookinfo(rb)
            b={"ask":a,"bid":d,"spread":spread,"at":float(rb["timestamp"])/1000}
            lev,why=assess(r,f,b,ctx)
            observations[m]=(f,b,lev,why)
        except Exception:
            observations[m]=(None,None,None,"research_lookup_failed")
    records=[]
    for m,(f,b,lev,why) in observations.items():
        r,pre=charts[m]
        if not r: continue
        # Use the quote contemporaneous with the flow, not a later refreshed quote.
        at=b.get("at",0) if b else time.time()
        valid=bool(b and 0<=time.time()-at<=600)
        profiles=profile(r,f,b,ctx,pre,lev,usable) if valid else []
        records.append({"at":at,"m":m,"regime":ctx["regime"],"chart":r,"flow":f,"quote":b,
            "precheck":pre,"assessment":why,"profiles":profiles,"stable":m in STABLE})
        # Identical exit rules isolate entry quality across profiles.
        for p in profiles:
            key=p+":"+m
            if at-s["seen"].get(key,0)<3600: continue
            s["seen"][key]=at
            entry=b["ask"]; bid=b["bid"]; value=net(entry,bid)
            record_id=key+":"+str(round(at,3))
            s["active"][record_id]={"p":p,"m":m,"at":at,"entry":entry,
                "regime":ctx["regime"],"stable":m in STABLE,"max":value,"min":value,
                "returns":{},"first":None,"second":None,"stop":None,"exit":None,"last":at,
                "features":{"ratio":r["ratio"],"change":r["change"],"buy":f["buy"],"obv":r["obv"],"spread":b["spread"]}}
            if p=="B_original_signal":
                s["active"][record_id]["entry_risk_experiment"]=entry_risk_experiment(r,f,b,ctx,time.time())
    append("signals",records,time.time())
    shock_study(s,quotes,charts,observations,ctx,time.time(),usable)

def advance(s,quotes,now):
    finished=[]
    for key,p in list(s["active"].items()):
        if p["m"] in EXCLUDED_MARKETS: continue
        b=quotes.get(p["m"])
        age=(now-p["at"])/60
        if b and b["at"]>p["last"]:
            t=b["at"]; elapsed=(t-p["at"])/60
            value=net(p["entry"],b["bid"]); p["last"]=t
            p["max"]=max(p["max"],value);p["min"]=min(p["min"],value)
            for h in HORIZONS:
                k=str(h)
                if k not in p["returns"] and elapsed>=h:
                    p["returns"][k]={"net":value,"age":round(elapsed,2)} if elapsed-h<=15 else None
            if value>=.03 and p["first"] is None:p["first"]=t
            if value>=.05 and p["second"] is None:p["second"]=t
            if value<=-.02 and p["stop"] is None:p["stop"]=t
            if p["exit"] is None:
                if value<=-.02 or value>=.05 or elapsed>=2880:
                    p["exit"]={"at":t,"net":value,"reason":"stop" if value<=-.02 else "target2" if value>=.05 else "48h"}
        if age>=2895:
            for h in HORIZONS:p["returns"].setdefault(str(h),None)
            finished.append(dict(p,id=key))
            del s["active"][key]
    s["seen"]={k:t for k,t in s["seen"].items() if now-t<7200}
    append("outcomes",finished,now)
def save(s):
    tmp=STATE.with_suffix(".tmp");tmp.write_text(json.dumps(s,ensure_ascii=False,allow_nan=False,separators=(",",":")),encoding="utf-8");tmp.replace(STATE)
