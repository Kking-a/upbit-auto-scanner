"""Independent paper-only research; no orders, no Telegram messages."""
import json, math, time
import statistics as st
import indicator_research as ind
from pathlib import Path
from datetime import datetime, timezone, timedelta

ROOT=Path("research")
STATE=ROOT/"state.json"
HORIZONS=(5,15,30,60,1440,2880)
FEE=.0005
VERSION="research-v1"
EXCLUDED_MARKETS=frozenset({"KRW-BTT","KRW-THETA","KRW-SNT"})
STABLE={"KRW-"+symbol for symbol in "USDT USDC RLUSD DAI USDS USDE USDG EURC USD1 PYUSD FDUSD TUSD USDD USDP USDB EURT GHO FRAX USDF USTC USDTB SUSDE USDT0 BUSD USD0 USDM USDX USAT USDH USDY USDR SUSD DOLA USDO USDN".split()}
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
    market_archive=s.setdefault("market_only_archive",{})
    for key,p in list(s["active"].items()):
        if p["m"] in STABLE:
            market_archive[key]=dict(p,archived_at=now,reason="stablecoin market context only")
            del s["active"][key]
    raw=v.orderbooks(list(charts))
    quotes={}
    for m,b in raw.items():
        try:
            a,d,spread,*_=v.bookinfo(b)
            if math.isfinite(a) and math.isfinite(d) and 0<d<=a:
                quotes[m]={"ask":a,"bid":d,"spread":spread,"at":float(b["timestamp"])/1000,
                    "bid_size":b["orderbook_units"][0].get("bid_size"),"ask_size":b["orderbook_units"][0].get("ask_size")}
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
    # Preserve market observations; do not create return-target trials for stablecoins.
    if r["m"] in STABLE: return []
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
    test_early_features()
    test_post_stop_research()
    test_entry_groups()
    test_persistence_study()


# Frozen entry-time tags. A remains the unmodified reference. No new trades.
def entry_groups(r,f,b,ctx,now):
    risk=entry_risk_experiment(r,f,b,ctx,now)
    px=b.get("ask"); support=r.get("support")
    distance=px/support-1 if all(isinstance(x,(int,float)) and math.isfinite(x) and x>0 for x in (px,support)) else None
    low_pass=bool(risk["quality_pass"] and distance is not None and 0<=distance<=.025
                  and r.get("rising") and r.get("obv",0)>0 and -.005<=r.get("change",1)<=.02)
    return {"version":"matched-entry-v1","A":True,"B":risk["market_pass"],"C":low_pass,
            "D":risk["market_pass"] and low_pass,"risk":risk,"low_distance":distance}

def test_entry_groups():
    r={"m":"KRW-TEST","support":99,"rising":True,"obv":.2,"change":.01}
    f={"buy":.7,"net":.4,"partial":False}
    b={"at":100,"ask":100,"spread":.001}
    ctx={"regime":"혼조","trends":{"KRW-BTC":[0,0,0],"KRW-ETH":[0,0,0]}}
    assert all(entry_groups(r,f,b,ctx,101)[k] for k in "ABCD")
    assert not entry_groups(dict(r,support=90),f,b,ctx,101)["C"]
    assert not entry_groups(r,f,b,dict(ctx,regime="하락"),101)["B"]

# Separate daily, keyed files: no duplicated cases after restart, no new API calls.
STOP_HORIZONS=(300,900,1800,3600,14400,86400,172800)
STOP_WINDOW=STOP_HORIZONS[-1]
STOP_TOLERANCE=300

def post_stop_research(trades,quotes,now):
    ROOT.mkdir(exist_ok=True)
    days={}
    for delta in (0,1,2,3):
        day=(datetime.fromtimestamp(now,timezone.utc)-timedelta(days=delta)).strftime("%Y%m%d")
        path=ROOT/("post-stop-"+day+".json")
        if path.exists(): days[day]=json.loads(path.read_text(encoding="utf-8"))
    dirty=set()
    for t in trades:
        m=t.get("market"); stop_at=t.get("exited_at")
        if m in EXCLUDED_MARKETS or m in STABLE or not isinstance(m,str): continue
        if not isinstance(stop_at,(int,float)) or not 0<=now-stop_at<=STOP_WINDOW+STOP_TOLERANCE: continue
        if not str(t.get("exit_reason","")).startswith("손절 기준 도달"): continue
        if not all(isinstance(t.get(k),(int,float)) and math.isfinite(t[k]) and t[k]>0 for k in ("entry","exit_bid","t1","t2")): continue
        day=datetime.fromtimestamp(stop_at,timezone.utc).strftime("%Y%m%d")
        key=t.get("pair_id") or f"{m}:{t.get('entered_at')}:{stop_at}"
        entries=days.setdefault(day,{})
        if key not in entries:
            entries[key]={"id":key,"market":m,"stopped_at":stop_at,"entry":t["entry"],
                "stop_bid":t["exit_bid"],"t1":t["t1"],"t2":t["t2"],"original_net":t.get("net_return"),
                "entry_regime":t.get("market_regime"),"entry_chart":t.get("chart"),"entry_flow":t.get("flow"),
                "entry_groups":t.get("entry_groups"),"exit_regime":t.get("exit_market_regime"),
                "min_bid":t["exit_bid"],"max_bid":t["exit_bid"],"last_at":stop_at,
                "observations":0,"first_rehit":None,"second_rehit":None,"checkpoints":{}}
            dirty.add(day)
    for day,entries in days.items():
        for p in entries.values():
            if p.get("complete") or p["market"] in EXCLUDED_MARKETS or p["market"] in STABLE: continue
            t0=p["stopped_at"]; q=quotes.get(p["market"])
            if q:
                at=q.get("at",0); bid=q.get("bid",0)
                if (isinstance(at,(int,float)) and isinstance(bid,(int,float)) and math.isfinite(bid) and bid>0
                    and 0<=now-at<=45 and at>p["last_at"] and at<=t0+STOP_WINDOW+STOP_TOLERANCE):
                    elapsed=at-t0
                    p["last_at"]=at; p["observations"]+=1; dirty.add(day)
                    if elapsed<=STOP_WINDOW:
                        p["min_bid"]=min(p["min_bid"],bid); p["max_bid"]=max(p["max_bid"],bid)
                        if (1+net(p["entry"],bid))*.999/1.001>=1: p.setdefault("cost_breakeven_at",at)
                        if bid>p["stop_bid"]: p.setdefault("rebound_at",at)
                        if bid<p["stop_bid"]: p.setdefault("further_drop_at",at)
                        if bid>=p["t1"] and p["first_rehit"] is None: p["first_rehit"]=at
                        if bid>=p["t2"] and p["second_rehit"] is None: p["second_rehit"]=at
                    for h in STOP_HORIZONS:
                        if elapsed>=h and str(h) not in p["checkpoints"]:
                            p["checkpoints"][str(h)]=({"at":at,"bid":bid,"actual_seconds":elapsed,
                                "net_from_entry":net(p["entry"],bid)} if elapsed-h<=STOP_TOLERANCE else None)
            for h in STOP_HORIZONS:
                if now>t0+h+STOP_TOLERANCE and str(h) not in p["checkpoints"]:
                    p["checkpoints"][str(h)]=None; dirty.add(day)
            if now>t0+STOP_WINDOW+STOP_TOLERANCE:
                p["complete"]=True; dirty.add(day)
    for day in dirty:
        path=ROOT/("post-stop-"+day+".json"); tmp=path.with_suffix(".tmp")
        tmp.write_text(json.dumps(days[day],ensure_ascii=False,allow_nan=False,separators=(",",":")),encoding="utf-8")
        tmp.replace(path)

def test_post_stop_research():
    import tempfile
    global ROOT
    previous=ROOT
    try:
        with tempfile.TemporaryDirectory() as d:
            ROOT=Path(d)
            t={"market":"KRW-TEST","entered_at":50,"exited_at":100,"entry":100,"exit_bid":97,
               "t1":103,"t2":105,"exit_reason":"손절 기준 도달","pair_id":"test"}
            post_stop_research([t,t,dict(t,market="KRW-BTT",pair_id="excluded")],{"KRW-TEST":{"at":400,"bid":106}},400)
            post_stop_research([t],{"KRW-TEST":{"at":1000,"bid":90}},1000)
            post_stop_research([t],{},100+STOP_WINDOW+STOP_TOLERANCE+1)
            rows=json.loads(next(ROOT.glob("post-stop-*.json")).read_text())
            assert len(rows)==1 and rows["test"]["first_rehit"]==400
            assert rows["test"]["second_rehit"]==400 and rows["test"]["min_bid"]==90
            assert rows["test"]["checkpoints"]["300"]["bid"]==106
            assert rows["test"]["checkpoints"]["172800"] is None and rows["test"]["complete"]
    finally:
        ROOT=previous

# Research only: compare pre-breakout hypotheses against all eligible controls.
EARLY_VERSION="early-reversal-v1"
def early_features(current, prior):
    r=current.get("chart") or {}
    at=current["at"]
    valid=[p for p in prior if 120<=at-p["at"]<=900 and p.get("chart")]
    if not r or not valid:
        return {"version":EARLY_VERSION,"eligible":False,"labels":[],"reason":"missing_chart_or_prior"}
    base=max(valid,key=lambda p:p["at"]); old=base["chart"]
    if any(not isinstance(x.get(k),(int,float)) or not math.isfinite(x[k]) for x in (r,old) for k in ("ratio","obv","support")):
        return {"version":EARLY_VERSION,"eligible":False,"labels":[],"reason":"missing_features"}
    mid=current["mid"]; support=r["support"]; spread=current.get("spread")
    if not (support>0 and base["mid"]>0 and isinstance(spread,(float,int)) and 0<=spread<=.012):
        return {"version":EARLY_VERSION,"eligible":False,"labels":[],"reason":"quote_quality"}
    move=mid/base["mid"]-1; gap=mid/support-1
    ratio_delta=r["ratio"]-old["ratio"]; obv_delta=r["obv"]-old["obv"]
    near=-.01<=gap<=.035; holding=move>=-.005
    improving=ratio_delta>=.25 or obv_delta>=.20
    labels=[]
    if near and holding and improving and r["ratio"]>=.8:
        labels.append("support_momentum_turn")
    if near and holding and improving and current.get("regime") in ("하락","급락") and move>0:
        labels.append("rising_in_weak_market")
    flows=[p for p in prior if 120<=at-p["at"]<=1200 and p.get("flow_usable") and p.get("flow")]
    prev=max(flows,key=lambda p:p["at"]) if flows else None
    f=current.get("flow") if current.get("flow_usable") else None
    buy=f.get("buy") if f else None
    old_buy=prev["flow"].get("buy") if prev else None
    if near and holding and isinstance(buy,(int,float)) and buy<=.35 and r["ratio"]>=1:
        labels.append("sell_pressure_price_resilience_proxy")
    if near and holding and isinstance(buy,(int,float)) and isinstance(old_buy,(int,float)) and buy>=.50 and buy-old_buy>=.15:
        labels.append("buy_flow_reversal")
    return {"version":EARLY_VERSION,"eligible":True,"labels":labels,"previous_at":base["at"],
        "move":move,"support_gap":gap,"ratio_delta":ratio_delta,"obv_delta":obv_delta,
        "buy":buy,"previous_buy":old_buy,"previous_flow_at":prev["at"] if prev else None}

def test_early_features():
    p={"at":1000,"mid":100,"chart":{"ratio":.8,"obv":-.4,"support":99},"flow_usable":True,"flow":{"buy":.2}}
    q={"at":1300,"mid":101,"spread":.002,"chart":{"ratio":1.5,"obv":.2,"support":99},"flow_usable":True,"flow":{"buy":.55},"regime":"하락"}
    assert {"support_momentum_turn","rising_in_weak_market","buy_flow_reversal"}<=set(early_features(q,[p])["labels"])
    assert not early_features(q,[])["eligible"]
    assert not early_features(q,[dict(p,at=1400)])["eligible"]
    assert not early_features(dict(q,spread=.03),[p])["eligible"]
    assert "buy_flow_reversal" not in early_features(dict(q,flow_usable=False),[p])["labels"]
    assert not early_features(dict(q,mid=110),[p])["labels"]

# Prospective research only. All comparisons use the same entry/endpoint.
PERSIST_VERSION="persistence-v1"
def breadth_snapshot(quotes,history,charts,now):
    eligible=set(charts)-EXCLUDED_MARKETS-STABLE
    up=down=flat=0
    for m in eligible:
        q=quotes.get(m)
        if not q: continue
        at=q.get("at",0); bid=q.get("bid",0); ask=q.get("ask",0)
        if not (0<=now-at<=45 and 0<bid<=ask): continue
        candidates=[p for p in history.get(m,[]) if 180<=at-p["at"]<=420 and p["mid"]>0]
        if not candidates: continue
        base=min(candidates,key=lambda p:abs(at-p["at"]-300))
        move=(bid+ask)/2/base["mid"]-1
        up+=int(move>0); down+=int(move<0); flat+=int(move==0)
    n=up+down+flat
    return {"eligible":len(eligible),"observed":n,"up":up,"down":down,"flat":flat,
            "down_share":down/n if n else None,"coverage":n/len(eligible) if eligible else 0}

def persistence_features(current,prior,breadth,old_breadth):
    at=current["at"]
    previous=[p for p in prior if 120<=at-p["at"]<=1200 and p.get("mid",0)>0]
    flows=[p for p in previous+[current] if p.get("flow_usable") and
           isinstance((p.get("flow") or {}).get("buy"),(int,float))]
    persistent=None
    if current in flows and len(flows)>=3 and at-flows[0]["at"]>=240:
        persistent=all(p["flow"]["buy"]>=.60 for p in flows[-3:])
    breadth_risk=None
    if breadth["coverage"]>=.70 and old_breadth and old_breadth.get("coverage",0)>=.70:
        breadth_risk=breadth["down_share"]>=.65 and breadth["down_share"]-old_breadth["down_share"]>=.15
    recovery=None
    if len(previous)>=2:
        values=[p["mid"] for p in previous]+[current["mid"]]
        hi=max(values[:-1]); lo=min(values[:-1])
        if hi>lo and lo/hi-1<=-.01:
            # A drawdown followed by a recovery, not a claim of a durable bottom.
            recovery=(current["mid"]-lo)/(hi-lo)
    return {"version":PERSIST_VERSION,"persistent_buy":persistent,
            "flow_samples":len(flows),"breadth_risk":breadth_risk,
            "recovery_fraction":recovery,"breadth":breadth,
            "previous_breadth":old_breadth}

def test_persistence_study():
    def p(t,mid,buy): return {"at":t,"mid":mid,"flow_usable":True,"flow":{"buy":buy}}
    b={"coverage":1.0,"down_share":.8}; old={"coverage":1.0,"down_share":.4}
    f=persistence_features(p(1300,100,.7),[p(1000,101,.65),p(1100,98,.7)],b,old)
    assert f["persistent_buy"] and f["breadth_risk"] and 0<f["recovery_fraction"]<1
    assert persistence_features(p(1300,100,.7),[],{"coverage":.1},old)["persistent_buy"] is None
    assert persistence_features(p(1300,100,.7),[],{"coverage":.1},old)["breadth_risk"] is None
    q={"KRW-TEST":{"at":1300,"bid":99,"ask":101}}
    h={"KRW-TEST":[p(1000,101,.6)]}
    assert breadth_snapshot(q,h,{"KRW-TEST":None,"KRW-BTT":None},1300)["down"]==1

# Independent event study: no entry filter, no recommendation, no extra API requests.
# Returns are quote midpoint movements, not executable fills. Overlapping windows are not independent.
SHOCK_HORIZONS={5:150,15:240,30:300,60:300}
def market_median(charts):
    values=[r.get("change") for m,(r,_) in charts.items() if m not in EXCLUDED_MARKETS|STABLE and r and ind.number(r.get("change"))]
    n=len(set(charts)-EXCLUDED_MARKETS-STABLE)
    return st.median(values) if n and len(values)>=.70*n else None

def research_indicators(r,f,q,prior,median):
    out=dict((r or {}).get("indicators",{}))
    if f and not f.get("partial",True): out.update(f.get("indicators",{}))
    if r and ind.number(r.get("change")) and median is not None:
        out["relative_strength"]=r["change"]-median
    if q:
        at=q.get("book_at",q.get("at",0))
        previous=[p for p in prior if 0<at-p.get("book_at",p["at"])<=420]
        if previous:
            val=ind.sampled_ofi(previous[-1],q)
            if val is not None: out["ofi_norm"]=val
    return out

def shock_study(s,quotes,charts,observations,ctx,now,usable):
    # Keep the rolling observation cache separate from the main paper ledger.
    cache=ROOT/"shock_history.json"
    history=json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else s.pop("shock_history",{})
    events=[]; counts={}; early_counts={}; early_outcomes=[]; persistence_counts={}; indicator_counts={}
    median=market_median(charts)
    breadth=breadth_snapshot(quotes,history,charts,now)
    old_breadth=s.get('persistence_breadth')
    if old_breadth and not 120<=now-old_breadth.get('at',0)<=900: old_breadth=None
    s['persistence_breadth']=dict(breadth,at=now)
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
        current.update(book_at=q.get("book_at",at),bid_size=q.get("bid_size"),ask_size=q.get("ask_size"))
        current["indicators"]=research_indicators(r,f,q,prior,median)
        current["indicator_flags"]=ind.flags(current["indicators"])
        current["early_reversal"]=early_features(current,prior)
        current["persistence"]=persistence_features(current,prior,breadth,old_breadth)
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
            early=base.get("early_reversal") or {}
            if early.get("eligible"):
                labels=early.get("labels",[])
                net_move=net(base["ask"],bid)
                for label in labels or ["no_early_label"]:
                    key=str(h)+":"+base["signal_state"]+":"+label
                    z=early_counts.setdefault(key,{"observed":0,"up3_net":0,"up5_net":0,"down3_net":0,"sum_net":0.0})
                    z["observed"]+=1
                    z["up3_net"]+=int(net_move>=.03); z["up5_net"]+=int(net_move>=.05)
                    z["down3_net"]+=int(net_move<=-.03); z["sum_net"]+=net_move
                if labels:
                    early_outcomes.append({"m":m,"at":at,"baseline_at":base["at"],"horizon_minutes":h,
                        "actual_minutes":(at-base["at"])/60,"net_ask_to_bid":net_move,
                        "baseline":base,"current":current,"version":EARLY_VERSION})
            frozen=base.get("persistence")
            if frozen:
                value=net(base["ask"],bid)
                # Each label has a true/false/missing denominator; no future filtering.
                tags={"persistent_buy":frozen["persistent_buy"],"breadth_risk":frozen["breadth_risk"],
                      "recovery_half":None if frozen["recovery_fraction"] is None else frozen["recovery_fraction"]>=.5}
                tags["combined"]=None if any(tags[k] is None for k in ("persistent_buy","breadth_risk")) else tags["persistent_buy"] and not tags["breadth_risk"]
                for label,flag in {"all":True,**tags}.items():
                    key=f"{h}:{label}:{flag}"
                    z=persistence_counts.setdefault(key,{"n":0,"positive":0,"up3":0,"down3":0,"sum_net":0.0})
                    z["n"]+=1; z["positive"]+=int(value>0); z["up3"]+=int(value>=.03); z["down3"]+=int(value<=-.03); z["sum_net"]+=value
            if "indicator_flags" in base:
                value=net(base["ask"],bid)
                for name,flag in {"all":True,**base["indicator_flags"]}.items():
                    key=f"{h}:{name}:{flag}"
                    z=indicator_counts.setdefault(key,{"n":0,"positive":0,"up3":0,"up5":0,"down3":0,"sum_net":0.0})
                    z["n"]+=1; z["positive"]+=int(value>0); z["up3"]+=int(value>=.03); z["up5"]+=int(value>=.05); z["down3"]+=int(value<=-.03); z["sum_net"]+=value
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
    append("early-outcomes",early_outcomes,now)
    append("early-coverage",[{"at":now,"version":EARLY_VERSION,"counts":early_counts,
        "note":"overlapping quote snapshots; hypothetical fee-adjusted outcomes, not actual trades or independent samples; labels can overlap"}],now)
    append("persistence-coverage",[{"at":now,"version":PERSIST_VERSION,"breadth":breadth,"counts":persistence_counts,
        "note":"overlapping endpoint observations, not target-first trades; missing flow not negative; sparse samples not continuous buying"}],now)
    append("indicator-coverage",[{"at":now,"version":ind.VERSION,"counts":indicator_counts,
        "note":"5m completed bars, sampled best-quote OFI, trade-volume price bins, market median 30m; endpoints not target-first; true/false/missing counted separately"}],now)
    append("shock-events",events,now)
    append("shock-coverage",[{"at":now,"version":"shock-v1","counts":counts,
        "note":"overlapping quote observations, not independent trades; absent horizon not counted"}],now)

def sparse_observation(m,v):
    """Keep valid trades independently of the book. Never create a paper entry."""
    row=dict(m=m,at=time.time(),research_only=True)
    try:
        ticks=v.api("trades/ticks",market=m,count=200)
        at=time.time()
        tape={x["sequential_id"]:x for x in ticks if 0<=at-x["timestamp"]/1000<300
              and x["ask_bid"] in ("ASK","BID") and 0<x["trade_price"]<math.inf and 0<x["trade_volume"]<math.inf}
        recent=[t for t in tape.values() if at-t["timestamp"]/1000<60]
        cash=lambda rows: sum(x["trade_price"]*x["trade_volume"] for x in rows)
        value=cash(recent)
        row.update(at=at,trades1=len(recent),cash1=value,prior_mean=max(0,cash(tape.values())-value)/4,
                   buy1=cash(x for x in recent if x["ask_bid"]=="BID"),partial=len(tape)>=200)
    except RuntimeError:
        raise
    except Exception as exc:
        row.update(error=type(exc).__name__,stage="ticks")
        return row
    for attempt in (1,2):
        row["book_attempts"]=attempt
        try:
            book=v.orderbooks([m]).get(m)
            _,_,spread,_,ad,bd=v.bookinfo(book)
            row.update(min_depth=min(ad,bd),spread=spread,book_at=book["timestamp"]/1000)
            return row
        except RuntimeError:
            raise
        except Exception as exc:
            if attempt==2:
                row.update(error=type(exc).__name__,stage="book")
                if isinstance(exc,ValueError) and str(exc) in ("호가 오래됨/없음","호가 이상","호가 잔량 없음"):
                    row["reason"]=str(exc)
                return row
            time.sleep(.8)


def sample(s,quotes,charts,existing,ctx,v,flow_sample,assess,usable):
    # Preserve the 16-market API budget: 8 rotating controls, up to 8 priority candidates.
    candidates=sorted(set(charts)-set(existing)-EXCLUDED_MARKETS)
    offset=int(s.get("offset",0))%max(1,len(candidates))
    rotated=candidates[offset:]+candidates[:offset]
    extra=rotated[:8]
    cache=ROOT/"shock_history.json"
    history=json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else {}
    priority=[]
    for m in rotated[8:]:
        r,pre=charts[m]; q=quotes.get(m)
        if m in STABLE or not r or not q: continue
        cur={"at":q["at"],"mid":(q["ask"]+q["bid"])/2,"spread":q["spread"],"chart":r,"regime":ctx["regime"]}
        features=early_features(cur,history.get(m,[]))
        if features.get("labels"):
            priority.append((len(features["labels"]),features["ratio_delta"]+features["obv_delta"],m))
    extra.extend(m for _,__,m in sorted(priority,reverse=True)[:8])
    extra.extend(m for m in rotated if m not in extra and len(extra)<16)
    s["offset"]=(offset+min(8,len(candidates)))%max(1,len(candidates))
    observations={m:r for m,r in existing.items() if m not in EXCLUDED_MARKETS|STABLE}
    sparse=[]
    for m in extra:
        r,pre=charts[m]
        if m in STABLE: continue
        if not r:
            sparse.append(sparse_observation(m,v))
            continue
        try:
            f=flow_sample(m,v.utcnow())
            rb=v.orderbooks([m])[m]; a,d,spread,*_=v.bookinfo(rb)
            b={"ask":a,"bid":d,"spread":spread,"at":float(rb["timestamp"])/1000,
                "bid_size":rb["orderbook_units"][0].get("bid_size"),"ask_size":rb["orderbook_units"][0].get("ask_size")}
            lev,why=assess(r,f,b,ctx)
            observations[m]=(f,b,lev,why)
        except Exception:
            observations[m]=(None,None,None,"research_lookup_failed")
    records=[]
    append("sparse",sparse,time.time())
    median=market_median(charts)
    for m,(f,b,lev,why) in observations.items():
        r,pre=charts[m]
        if not r: continue
        # Use the quote contemporaneous with the flow, not a later refreshed quote.
        at=b.get("at",0) if b else time.time()
        valid=bool(b and 0<=time.time()-at<=600)
        profiles=profile(r,f,b,ctx,pre,lev,usable) if valid else []
        indicator_values=research_indicators(r,f,b,history.get(m,[]),median) if valid else {}
        records.append({"at":at,"m":m,"regime":ctx["regime"],"chart":r,"flow":f,"quote":b,
            "indicators":indicator_values,"indicator_flags":ind.flags(indicator_values),
            "precheck":pre,"assessment":why,"profiles":profiles,"stable":m in STABLE})
        # Identical exit rules isolate entry quality across profiles.
        for p in profiles:
            key=p+":"+m
            if at-s["seen"].get(key,0)<3600 or any(x["m"]==m and x["p"]==p and x["exit"] is None for x in s["active"].values()): continue
            s["seen"][key]=at
            entry=b["ask"]; bid=b["bid"]; value=net(entry,bid)
            record_id=key+":"+str(round(at,3))
            s["active"][record_id]={"p":p,"m":m,"at":at,"entry":entry,
                "regime":ctx["regime"],"stable":m in STABLE,"max":value,"min":value,
                "returns":{},"first":None,"second":None,"stop":None,"exit":None,"last":at,
                "features":{"ratio":r["ratio"],"change":r["change"],"buy":f["buy"],"obv":r["obv"],"spread":b["spread"]}}
            if p=="B_original_signal":
                s["active"][record_id]["entry_risk_experiment"]=entry_risk_experiment(r,f,b,ctx,time.time())
                s["active"][record_id]["entry_groups"]=entry_groups(r,f,b,ctx,time.time())
                trial=s["active"][record_id]
                trial["indicators"]=indicator_values; trial["indicator_flags"]=ind.flags(indicator_values)
                atr=indicator_values.get("atr_pct")
                if ind.number(atr) and atr>0:
                    trial["atr_trial"]={"stop_net":-max(.01,min(.04,1.5*atr)),"exit":None}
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
            atr=p.get("atr_trial")
            if atr and atr["exit"] is None and (value<=atr["stop_net"] or value>=.05 or elapsed>=2880):
                atr["exit"]={"at":t,"net":value,"reason":"stop" if value<=atr["stop_net"] else "target2" if value>=.05 else "48h"}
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
