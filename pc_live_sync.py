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
from pc_live_notify import read_members

ROOT=Path(os.environ.get("LOCALAPPDATA",str(Path.home())))/"UpbitResearch"
LIVE=ROOT/"live"
STATE=ROOT/"sync-state-market-only-v2.json" # Rebuild retained aggregates; preserve old state file.
API="https://api.github.com/repos/Kking-a/upbit-pc-research"
DEST="/contents/pc_summary.json"
LABELS={"control","buy_flow_reversal","early_volume_turn","sell_pressure_resilience_proxy",
        "up3_short_window","down3_short_window","early_entry_ready","breakout_continuation"}
HORIZONS={60,300,900,1800,3600}
MARKET_ONLY={"KRW-USDT","KRW-USDC","KRW-RLUSD","KRW-DAI","KRW-USDS"}

def fresh():
    return {"version":1,"offsets":{},"days":{}}

def collect(s, day, rows):
    b=s["days"].setdefault(day,{"observations":{},"outcomes":{},"markets":{}})
    for row in rows:
        for r in row.get("records",[]):
            labels=set(r.get("labels",[])) & LABELS
            m=r.get("m","")
            if m in MARKET_ONLY: continue
            if not m.startswith("KRW-") or not m[4:].isalnum() or len(m)>24:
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

def refresh(s):
    cutoff=(datetime.now(timezone.utc)-timedelta(days=6)).strftime("%Y%m%d")
    s["days"]={k:v for k,v in s["days"].items() if k>=cutoff}
    s["offsets"]={k:v for k,v in s["offsets"].items() if k>=cutoff}
    for p in sorted(LIVE.glob("events-*.jsonl.gz")):
        day=p.name[7:15]
        if len(day)!=8 or not day.isdigit() or day<cutoff:
            continue
        offset=s["offsets"].get(day,0)
        size=p.stat().st_size
        if size<offset:
            s["days"].pop(day,None)
            offset=0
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
        r=session.get(API+DEST,params={"ref":branch},timeout=15,allow_redirects=False)
        if r.status_code not in (200,404):
            raise RuntimeError("File check HTTP "+str(r.status_code))
        data={"version":"pc-aggregate-v1","updated_utc":datetime.now(timezone.utc).isoformat(),
              "note":"UTC file days; stablecoins excluded from return aggregates, raw local market summaries retained; overlapping research labels and observations; returns are hypothetical bid/ask fee-adjusted endpoint returns, not actual trades or target-first success; missing outcomes excluded from n; unobserved restart gaps possible.",
              "days":s["days"]}
        payload=json.dumps(data,ensure_ascii=True,separators=(",",":"),allow_nan=False).encode()
        if len(payload)>1_000_000:
            raise RuntimeError("Aggregate upload size exceeds limit")
        body={"message":"Update private PC research aggregates","branch":branch,
              "content":base64.b64encode(payload).decode("ascii")}
        if r.status_code==200:
            body["sha"]=r.json()["sha"]
        r=session.put(API+DEST,json=body,timeout=30,allow_redirects=False)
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
