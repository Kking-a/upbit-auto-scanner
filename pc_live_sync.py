"""Export aggregate PC research statistics only to a fixed private repository.
No raw trades, quotes, chat IDs, tokens or local paths are uploaded.
"""
import argparse
import base64
import json
import math
import os
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import keyring
import requests
import indicator_research as ind
import thin_book_research as thin
from pc_live_notify import read_members, POST_STOP_HORIZONS, EXCLUDED, net

ROOT=Path(os.environ.get("LOCALAPPDATA",str(Path.home())))/"UpbitResearch"
LIVE=ROOT/"live"
STATE=ROOT/"sync-state-market-only-v2.json" # Rebuild retained aggregates; preserve old state file.
API="https://api.github.com/repos/Kking-a/upbit-pc-research"
DEST="/contents/pc_summary.json"
LABELS={"control","buy_flow_reversal","early_volume_turn","sell_pressure_resilience_proxy",
        "up3_short_window","down3_short_window","early_entry_ready","breakout_continuation",
        "prebreakout_flow","prebreakout_depth","prebreakout_compression",
        "persistent_buy_flow","ask_depth_refill_proxy","drawdown_recovery_proxy",thin.LABEL}
HORIZONS={60,300,900,1800,3600}
from research_v1 import STABLE as MARKET_ONLY

def fresh():
    return {"version":1,"offsets":{},"days":{}}

def collect(s, day, rows):
    b=s["days"].setdefault(day,{"observations":{},"outcomes":{},"markets":{}})
    for row in rows:
        for r in row.get("records",[]):
            labels=set(r.get("labels",[])) & LABELS
            m=r.get("m","")
            if m in EXCLUDED: continue
            if not m.startswith("KRW-") or not m[4:].isalnum() or len(m)>24:
                continue
            if r.get("kind")=="indicator_endpoint":
                h=r.get("horizon_sec"); value=r.get("net"); flags=r.get("flags")
                if h not in HORIZONS or not ind.number(value) or not isinstance(flags,dict): continue
                for name,flag in {"all":True,**{k:flags.get(k) for k in ind.LABELS}}.items():
                    if flag is not None and type(flag) is not bool: continue
                    key=f"{h}:{name}:{flag}"
                    a=b.setdefault("indicator_endpoints",{}).setdefault(key,{"n":0,"positive":0,"up3":0,"up5":0,"down3":0,"sum_net":0.0})
                    a["n"]+=1; a["positive"]+=int(value>0); a["up3"]+=int(value>=.03)
                    a["up5"]+=int(value>=.05); a["down3"]+=int(value<=-.03); a["sum_net"]+=value
                continue
            if r.get("kind")=="shock_audit":
                h=r.get("horizon_sec"); direction=r.get("direction"); move=r.get("move")
                if h not in HORIZONS or direction not in ("up","down","neutral") or not isinstance(move,(int,float)) or not math.isfinite(move): continue
                key=str(h)+":"+direction
                a=b.setdefault("shock_audit",{}).setdefault(key,{"n":0,"move_sum":0.0,"up5":0,"down5":0,"up10":0,"down10":0,"labels":{},"features":{}})
                a["n"]+=1; a["move_sum"]+=move
                a["up5"]+=int(move>=.05); a["down5"]+=int(move<=-.05)
                a["up10"]+=int(move>=.10); a["down10"]+=int(move<=-.10)
                for label in set(r.get("baseline_labels",[])) & LABELS:
                    a["labels"][label]=a["labels"].get(label,0)+1
                for window,f in r.get("baseline_features",{}).items():
                    if window not in ("60","300","900","1800","3600") or not isinstance(f,dict): continue
                    w=a["features"].setdefault(window,{"n":0,"values":{}}); w["n"]+=1
                    for name in ("move","range","old_range","cash","cash_ratio","buy","old_buy","large_buy","large_sell","large_buy_n","large_sell_n","trades","spread","bid_change","ask_change","imbalance","buy_min_thirds","ask_refill_fraction","recovery_fraction",*ind.FIELDS):
                        value=f.get(name)
                        if isinstance(value,(int,float)) and math.isfinite(value):
                            v=w["values"].setdefault(name,{"n":0,"sum":0.0}); v["n"]+=1; v["sum"]+=value
                if direction!="neutral":
                    k=b.setdefault("shock_markets",{}).setdefault(m,{})
                    k[key]=k.get(key,0)+1
                continue
            if r.get("kind")=="observation":
                for label in labels:
                    b["observations"][label]=b["observations"].get(label,0)+1
                    k=b["markets"].setdefault(m,{})
                    k[label]=k.get(label,0)+1
            elif r.get("kind")=="outcome" and r.get("horizon_sec") in HORIZONS:
                for label in labels:
                    key=label+":"+str(r["horizon_sec"])
                    z=b["outcomes"].setdefault(key,{"n":0,"missing":0,"positive":0,"up3":0,"up5":0,"down3":0,"sum_net":0.0})
                    v=r.get("net")
                    if not isinstance(v,(float,int)) or not math.isfinite(v):
                        z["missing"]+=1
                        continue
                    z["n"]+=1
                    z["positive"]+=int(v>0)
                    z["up3"]+=int(v>=.03)
                    z["up5"]+=int(v>=.05)
                    z["down3"]+=int(v<=-.03)
                    z["sum_net"]+=v
                    if label not in {"buy_flow_reversal","early_volume_turn","early_entry_ready","prebreakout_flow","control",thin.LABEL}: continue
                    path=r.get("path")
                    if not isinstance(path,dict): continue
                    a=b.setdefault("reversal_paths",{}).setdefault(key,{"n":0,"gap":0,"max_net_sum":0.0,"min_net_sum":0.0,"t1_first":{},"t2_first":{}})
                    a["n"]+=1
                    if path.get("gap"):
                        a["gap"]+=1
                        continue
                    for field in ("max_net","min_net"):
                        value=path.get(field)
                        if ind.number(value): a[field+"_sum"]+=value
                    for field in ("t1_first","t2_first"):
                        value=path.get(field)
                        if value in ("target","stop","neither"):
                            a[field][value]=a[field].get(value,0)+1

def refresh(s):
    cutoff=(datetime.now(timezone.utc)-timedelta(days=6)).strftime("%Y%m%d")
    for p in sorted(LIVE.glob("events-*.jsonl.gz")):
        day=p.name[7:15]
        if len(day)!=8 or not day.isdigit() or day<cutoff:
            continue
        offset=s["offsets"].get(day,0)
        size=p.stat().st_size
        if size<offset:
            raise RuntimeError("Event file shrank. Preserving prior offsets")
        # Bounded compressed reads; continue from saved byte offset next run.
        for _ in range(64):
            if offset>=size: break
            rows,end=read_members(p,offset)
            if end<=offset: break
            collect(s,day,rows)
            offset=end
            s["offsets"][day]=offset
            if offset>=size: break
    ROOT.mkdir(parents=True,exist_ok=True)
    temp=STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(s,separators=(",",":")),encoding="utf-8")
    os.replace(temp,STATE)
    return s

def signal_research(path):
    # Read only local tracking data; export aggregate counts, never raw quotes or IDs.
    if not path.exists():
        return {"status":"no_tracking_database"}
    import sqlite3
    from collections import defaultdict
    result={"status":"ok","groups":{},"post_stop":{}}
    try:
        from contextlib import closing
        with closing(sqlite3.connect(str(path),timeout=15)) as db:
            db.row_factory=sqlite3.Row
            cutoff=time.time()-7*86400
            rows=db.execute("""SELECT s.*,e.features,p.min_bid,p.max_bid,p.last_at AS post_stop_last_at,p.first_rehit,p.second_rehit
                FROM signals s LEFT JOIN entry_context e ON s.id=e.signal
                LEFT JOIN post_stop_summary p ON s.id=p.signal WHERE s.started>=?""",(cutoff,)).fetchall()
            for row in rows:
                if row["market"] in EXCLUDED: continue
                source="V20" if row["id"].startswith("V20:") else "PC"
                outcome=("stop" if row["stopped_at"] is not None else "t2" if row["status"]=="complete"
                         else "t1_only" if row["first_hit"] else row["status"])
                bucket=datetime.fromtimestamp(row["started"],timezone.utc).strftime("%Y%m%d-%H")
                for key in (source+":"+outcome,source+":"+bucket+":"+outcome):
                    g=result["groups"].setdefault(key,{"n":0,"first_hit":0,"features":{}})
                    g["n"]+=1; g["first_hit"]+=int(bool(row["first_hit"]))
                    if row["features"]:
                        for k,v in json.loads(row["features"]).items():
                            if type(v) in (int,float) and math.isfinite(v):
                                a=g["features"].setdefault(k,{"n":0,"sum":0.0})
                                a["n"]+=1; a["sum"]+=v
                if row["stopped_at"] is None: continue
                g=result["post_stop"].setdefault(source,{"n":0,"observed":0,"t1_rehit":0,"t2_rehit":0,
                    "min_from_stop_sum":0.0,"max_from_stop_sum":0.0,"horizons":{}})
                g["n"]+=1
                if (row["min_bid"] is not None and row["stopped_price"]>0
                    and row["post_stop_last_at"]>row["stopped_at"]):
                    g["observed"]+=1
                    g["min_from_stop_sum"]+=row["min_bid"]/row["stopped_price"]-1
                    g["max_from_stop_sum"]+=row["max_bid"]/row["stopped_price"]-1
                    g["t1_rehit"]+=int(row["first_rehit"] is not None)
                    g["t2_rehit"]+=int(row["second_rehit"] is not None)
                for h,at,bid in db.execute("SELECT horizon,at,bid FROM post_stop_checkpoints WHERE signal=?",(row["id"],)):
                    a=g["horizons"].setdefault(str(h),{"n":0,"missing":0,"net_sum":0.0})
                    if bid is None: a["missing"]+=1
                    else: a["n"]+=1; a["net_sum"]+=net(row["entry"],bid)
    except sqlite3.Error:
        return {"status":"tracking_database_unavailable_or_not_migrated"}
    return result

def publish(s):
    token=(keyring.get_password("UpbitResearch","github_sync_token") or "").strip()
    if not token:
        raise RuntimeError("GitHub token missing")
    headers={"Authorization":"Bearer "+token,"Accept":"application/vnd.github+json",
             "X-GitHub-Api-Version":"2022-11-28"}
    with requests.Session() as session:
        session.headers.update(headers)
        r=session.get(API,timeout=15,allow_redirects=False)
        if r.status_code!=200:
            raise RuntimeError("Repository check HTTP "+str(r.status_code))
        info=r.json()
        if info.get("private") is not True or info.get("full_name","").lower()!="kking-a/upbit-pc-research":
            raise RuntimeError("Refusing upload: target must be the designated private repository")
        branch=info["default_branch"]
        r=session.get(API+DEST,headers={'Accept':'application/vnd.github.object+json'},params={"ref":branch},timeout=15,allow_redirects=False)
        if r.status_code not in (200,404):
            raise RuntimeError("File check HTTP "+str(r.status_code))
        data={"version":"pc-aggregate-v1","updated_utc":datetime.now(timezone.utc).isoformat(),
              "note":"UTC file days; stablecoins excluded from return aggregates, raw local market summaries retained; overlapping research labels and observations; returns are hypothetical bid/ask fee-adjusted endpoint returns, not actual trades or target-first success; missing outcomes excluded from n; unobserved restart gaps possible. Shock audit compares earlier features by horizon and direction; overlapping windows and different sampling rates mean group counts are not calibrated probabilities. Depth changes are proxies, not proof of executed wall consumption.",
              "days":{k:v for k,v in s["days"].items() if k>=(datetime.now(timezone.utc)-timedelta(days=6)).strftime("%Y%m%d")},"signal_research":signal_research(ROOT/"pc-signal-tracking-v1.sqlite3")}
        payload=json.dumps(data,ensure_ascii=True,separators=(",",":"),allow_nan=False).encode()
        if len(payload)>10_000_000:
            raise RuntimeError("Aggregate upload size exceeds limit")
        body={"message":"Update private PC research aggregates","branch":branch,
              "content":base64.b64encode(payload).decode("ascii")}
        if r.status_code==200:
            body["sha"]=r.json()["sha"]
        # Keep the original file SHA across retries. Never replace a concurrent snapshot.
        for attempt in range(4):
            r=session.put(API+DEST,json=body,timeout=30,allow_redirects=False)
            if r.status_code not in (409,429,502,503,504): break
            time.sleep(2**attempt)
        if r.status_code not in (200,201):
            raise RuntimeError("Upload HTTP "+str(r.status_code))
    print("Private sync OK | aggregate bytes="+str(len(payload)),flush=True)

def heartbeat():
    """Publish only a health timestamp to the designated private repository."""
    now=time.time()
    sf=ROOT/"supervisor-status.txt"
    nf=ROOT/"notifier-health.txt"
    summary=LIVE/("summary-"+datetime.now(timezone.utc).strftime("%Y%m%d")+".jsonl.gz")
    try:
        if not all(0<=now-p.stat().st_mtime<=90 for p in (sf,nf,summary)):
            return
        if "collector=running" not in sf.read_text(encoding="utf-8") or nf.read_text(encoding="utf-8")!="OK":
            return
    except OSError:
        return
    token=(keyring.get_password("UpbitResearch","github_sync_token") or "").strip()
    if not token: return
    headers={"Authorization":"Bearer "+token,"Accept":"application/vnd.github+json"}
    with requests.Session() as s:
        s.headers.update(headers)
        r=s.get(API,timeout=10,allow_redirects=False)
        if r.status_code!=200: return
        info=r.json()
        if info.get("private") is not True or info.get("full_name","").lower()!="kking-a/upbit-pc-research": return
        branch=info["default_branch"]
        url=API+"/contents/pc_health.json"
        r=s.get(url,params={"ref":branch},timeout=10,allow_redirects=False)
        if r.status_code not in (200,404): return
        payload={"version":1,"at":int(time.time())}
        body={"message":"Update PC health timestamp","branch":branch,"content":base64.b64encode(json.dumps(payload).encode()).decode()}
        if r.status_code==200: body["sha"]=r.json()["sha"]
        r=s.put(url,json=body,timeout=15,allow_redirects=False)
        if r.status_code not in (200,201): print("Health upload failed",flush=True)

def write_status(value):
    ROOT.mkdir(parents=True,exist_ok=True)
    p=ROOT/"sync-status.txt"
    t=p.with_suffix(".tmp")
    t.write_text(datetime.now(timezone.utc).isoformat()+" "+value,encoding="utf-8")
    os.replace(t,p)

def once():
    s=json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else fresh()
    publish(refresh(s))
    write_status("OK")

def selftest():
    s=fresh()
    collect(s,"20261205",[{"records":[{"kind":"observation","m":"KRW-TEST","labels":["buy_flow_reversal"]},
        {"kind":"outcome","m":"KRW-TEST","labels":["buy_flow_reversal"],"horizon_sec":300,"net":.04},
        {"kind":"outcome","m":"KRW-TEST","labels":["buy_flow_reversal"],"horizon_sec":300,"net":None}]}])
    z=s["days"]["20261205"]["outcomes"]["buy_flow_reversal:300"]
    assert z["n"]==1 and z["missing"]==1 and z["up3"]==1 and z["up5"]==0
    collect(s,"20261205",[{"records":[{"kind":"observation","m":"KRW-RLUSD","labels":["buy_flow_reversal"]},{"kind":"outcome","m":"KRW-RLUSD","labels":["buy_flow_reversal"],"horizon_sec":300,"net":.05}]}])
    assert z["n"]==1 and "KRW-RLUSD" not in s["days"]["20261205"]["markets"]
    collect(s,"20261205",[{"records":[{"kind":"shock_audit","m":"KRW-TEST","horizon_sec":300,"direction":"up","move":.10,"baseline_labels":["prebreakout_flow"],"baseline_features":{"300":{"buy":.7,"cash_ratio":2}}}]}])
    a=s["days"]["20261205"]["shock_audit"]["300:up"]
    assert a["n"]==1 and a["up10"]==1 and a["labels"]["prebreakout_flow"]==1
    assert a["features"]["300"]["values"]["buy"]["sum"]==.7
    import tempfile
    from pc_live_notify import tracking_db,register_signals,advance_quote
    with tempfile.TemporaryDirectory() as d:
        path=Path(d)/"tracking.sqlite3"; db=tracking_db(path); now=time.time()
        register_signals(db,[dict(m="KRW-TEST",stage=2,at=now,levels=dict(entry=100,t1=103,t2=105,stop=98),entry_features={"buy":.7})],now)
        advance_quote(db,"KRW-TEST",now+1,97); advance_quote(db,"KRW-TEST",now+301,106)
        db.close(); report=signal_research(path)
        assert report["groups"]["PC:stop"]["features"]["buy"]["n"]==1
        assert report["post_stop"]["PC"]["t2_rehit"]==1
        assert report["post_stop"]["PC"]["horizons"]["300"]["n"]==1
    collect(s,"20261205",[{"records":[{"kind":"indicator_endpoint","m":"KRW-TEST","horizon_sec":300,"net":.04,"flags":{"ind_rvol":True}}]}])
    a=s["days"]["20261205"]["indicator_endpoints"]
    assert a["300:ind_rvol:True"]["up3"]==1 and a["300:ind_ofi_positive:None"]["n"]==1
    print("Sync self-test OK")

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--self-test",action="store_true")
    p.add_argument("--loop",action="store_true")
    a=p.parse_args()
    if a.self_test:
        selftest()
    else:
        next_sync=0
        while True:
            if a.loop:
                try:
                    heartbeat()
                except Exception:
                    print("PC health update failed",flush=True)
            if time.monotonic()<next_sync:
                time.sleep(300)
                continue
            try:
                once()
            except Exception as e:
                # Do not print network exception URLs, headers, or credentials.
                print("Private sync failed | "+(str(e) if type(e) is RuntimeError else type(e).__name__),flush=True)
                try:
                    write_status("FAIL "+type(e).__name__)
                except OSError:
                    pass
                if not a.loop:
                    raise SystemExit(1) from None
            if not a.loop: break
            next_sync=time.monotonic()+1800
            time.sleep(300)
