"""Historical candle-only research. No keys, orders, Telegram or live-state writes."""
import argparse
import json
import time
from pathlib import Path
import numpy as np
import pandas as pd
import requests
from research_v1 import EXCLUDED_MARKETS

API = "https://api.upbit.com/v1"
STEP = 300
FEE = 0.0005
SLIP = 0.001
PROFILES = {"relaxed": (1e6, .8, -.03, .05), "v20_chart": (1e7, 1.2, -.005, .025),
            "strict_chart": (1e7, 2., -.005, .025)}
EXITS = [(t,s,h) for t in (.03,.05) for s in (.02,.03,.04) for h in (24,48)]
SESSION = requests.Session()

def get(path, **params):
    for attempt in range(5):
        time.sleep(.22)
        try:
            r = SESSION.get(API+path, params=params, timeout=20)
            if r.status_code == 418:
                raise SystemExit("Upbit temporary ban: stop requests")
            if r.status_code == 429:
                time.sleep(5*(attempt+1))
                continue
            r.raise_for_status()
            return r.json()
        except requests.RequestException:
            if attempt == 4:
                raise
            time.sleep(2**attempt)
    raise RuntimeError("rate limit retries exhausted")

def fetch(m, start, end):
    rows = []
    cursor = end
    while cursor > start:
        to = pd.Timestamp(cursor, unit="s", tz="UTC").isoformat()
        batch = get("/candles/minutes/5", market=m, count=200, to=to)
        if not batch:
            break
        rows.extend(batch)
        nxt = int(pd.Timestamp(batch[-1]["candle_date_time_utc"], tz="UTC").timestamp())
        if nxt >= cursor:
            raise ValueError("non-decreasing candle cursor")
        cursor = nxt
        if len(batch) < 200:
            break
    if not rows:
        return pd.DataFrame()
    f = pd.DataFrame(rows)
    f["ts"] = pd.to_datetime(f.candle_date_time_utc, utc=True).map(lambda x: int(x.timestamp()))
    f = f.drop_duplicates("ts").set_index("ts").sort_index()
    return f.loc[(f.index>=start)&(f.index<end),
        ["opening_price","high_price","low_price","trade_price","candle_acc_trade_price","candle_acc_trade_volume"]]

def features(f):
    idx = np.arange(f.index.min(), f.index.max()+STEP, STEP)
    d = f.reindex(idx)
    p = d.trade_price
    c = d.candle_acc_trade_price
    v = d.candle_acc_trade_volume
    lo = d.low_price
    recent = c.rolling(6).mean()
    baseline = c.shift(6).rolling(42).mean()
    obv = (np.sign(p.diff())*v).rolling(6).sum()/v.rolling(6).sum()
    rising = lo.rolling(3).min() >= lo.shift(3).rolling(3).min()
    vw = c.rolling(12).sum()/v.rolling(12).sum()
    return d, pd.DataFrame({"cash":c.rolling(6).sum(),"ratio":recent/baseline,
        "change":p/p.shift(6)-1,"obv":obv,"rising":rising,"vwap":vw,
        "support":lo.rolling(6).min()}, index=idx)

def regimes(frames):
    a = []
    for f in frames:
        p = f.trade_price.reindex(np.arange(f.index.min(),f.index.max()+STEP,STEP))
        a.append(pd.DataFrame({"r15":p/p.shift(3)-1,"r60":p/p.shift(12)-1}))
    d = a[0].join(a[1], lsuffix="_b", rsuffix="_e", how="outer")
    valid = d.notna().all(axis=1)
    crash = (d.r15_b<=-.012)|(d.r15_e<=-.012)|(d.r60_b<=-.025)|(d.r60_e<=-.025)
    return pd.Series(np.select([~valid,crash,(d.r60_b>0)&(d.r60_e>0),
        (d.r60_b<0)&(d.r60_e<0)],["unknown","crash","up","down"],default="mixed"),index=d.index)

def net(entry, exit_price):
    return exit_price*(1-SLIP)*(1-FEE)/(entry*(1+FEE))-1

def simulate(d, x, reg, start, split, end):
    idx = d.index.to_numpy()
    op,hi,lo,cl = [d[k].to_numpy() for k in ("opening_price","high_price","low_price","trade_price")]
    upper = np.minimum(cl*1.005,x.vwap.to_numpy()*1.02)
    out = []
    # Signal at close; enter only at following open. Per configuration no overlapping same-market trades.
    for profile,(cash,ratio,lower,higher) in PROFILES.items():
        mask = (x.cash>=cash)&(x.ratio>=ratio)&x.change.between(lower,higher)&(x.rising|(x.obv>0))
        if profile=="strict_chart":
            mask &= x.rising&(x.obv>0)
        candidates = np.flatnonzero(mask.to_numpy() & ((idx//STEP)%3==0))
        for target,stop,hours in EXITS:
            horizon = hours*12
            for phase, a,b in (("train",start,split),("holdout",split,end)):
                last = -1
                for i in candidates:
                    j = i+1
                    if j<=last or j+horizon-1>=len(idx) or idx[j]<a or idx[j]+hours*3600>b:
                        continue
                    market_regime = reg.get(idx[i],"unknown")
                    if market_regime in ("unknown","crash"):
                        continue
                    entry = op[j]*(1+SLIP)
                    if not np.isfinite(entry) or entry<=0 or entry>upper[i]:
                        continue
                    # Do not infer fills in missing bars. Stop first if both touch in one candle.
                    k = j+horizon-1
                    valid = np.isfinite(op[j:k+1]) & np.isfinite(hi[j:k+1]) & np.isfinite(lo[j:k+1]) & np.isfinite(cl[j:k+1])
                    gaps = np.flatnonzero(~valid)
                    factor = entry*(1+FEE)/((1-SLIP)*(1-FEE))
                    tp = factor*(1+target)
                    sl = factor*(1-stop)
                    hit = np.flatnonzero((lo[j:k+1]<=sl)|(hi[j:k+1]>=tp))
                    if len(gaps) and (not len(hit) or gaps[0] <= hit[0]):
                        k = j+int(gaps[0])
                        out.append([profile,target,stop,hours,phase,market_regime,int(idx[j]),int(idx[k]+STEP),None,"unobservable"])
                        last = k
                        continue
                    if len(hit):
                        k = j+int(hit[0])
                        if lo[k]<=sl:
                            price,reason = min(op[k],sl),"stop"
                        else:
                            price,reason = tp,"target"
                    else:
                        price,reason = cl[k],"timeout"
                    ret = net(entry,price)
                    out.append([profile,target,stop,hours,phase,market_regime,int(idx[j]),int(idx[k]+STEP),float(ret),reason])
                    last = k
    return out

def summarize(rows):
    if not rows:
        return []
    d = pd.DataFrame(rows,columns=["profile","target","stop","hours","phase","regime","entry_at","exit_at","net","reason"])
    result = []
    for keys,g in d.groupby(["profile","target","stop","hours","phase","regime"]):
        v = g.net
        result.append(dict(zip(["profile","target","stop","hours","phase","regime"],[k.item() if isinstance(k,np.generic) else k for k in keys]),
            n=int(v.count()),unobservable=int(v.isna().sum()),wins=int((v>0).sum()),net_sum=float(v.sum()),mean=float(v.mean()) if v.count() else None,
            target_hits=int((g.reason=="target").sum()),stop_hits=int((g.reason=="stop").sum())))
    return result

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--days",type=int,default=90,choices=[30,90,180])
    p.add_argument("--shards",type=int,default=1)
    p.add_argument("--shard",type=int,default=0)
    p.add_argument("--end",type=int,required=True)
    args=p.parse_args()
    end=args.end//STEP*STEP
    start=end-args.days*86400
    split=end-7*86400
    markets=sorted(x["market"] for x in get("/market/all") if x["market"].startswith("KRW-") and x["market"] not in EXCLUDED_MARKETS)
    reg=regimes([fetch(m,start-4*3600,end) for m in ("KRW-BTC","KRW-ETH")])
    root=Path("historical_results")
    root.mkdir(exist_ok=True)
    output=root/f"shard-{args.shard}.json"
    report={"version":"historical-v1","days":args.days,"start":start,"split":split,"end":end,
        "universe":"currently listed KRW markets, user exclusions applied; survivorship bias","excluded_markets":sorted(EXCLUDED_MARKETS),"fee_each_side":FEE,"slippage_each_side":SLIP,
        "limitations":["candle-only proxy, no historical orderbook or trade-side flow","missing-bar outcomes censored and counted; missing signal bars excluded",
        "holdout for evaluation only, not optimization","returns are individual hypothetical trades, not portfolio returns"],
        "markets":{},"errors":{}}
    for m in markets[args.shard::args.shards]:
        try:
            f=fetch(m,start-4*3600,end)
            if len(f)<48:
                report["markets"][m]={"bars":len(f),"stats":[],"coverage":"insufficient"}
                continue
            d,x=features(f)
            rows=simulate(d,x,reg,start,split,end)
            report["markets"][m]={"bars":len(f),"first":int(f.index.min()),"last":int(f.index.max()),"stats":summarize(rows)}
        except Exception as exc:
            report["errors"][m]=str(exc)
        output.write_text(json.dumps(report,ensure_ascii=False,allow_nan=False),encoding="utf-8")
        print(m,len(report["markets"]),len(report["errors"]),flush=True)
    output.write_text(json.dumps(report,ensure_ascii=False,allow_nan=False),encoding="utf-8")

if __name__=="__main__":
    main()
