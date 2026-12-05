"""Independent historical up/down event study; no orders or live-state writes."""
import argparse
import json
from pathlib import Path
import numpy as np
import pandas as pd
from historical_backtest import fetch, get, FEE, SLIP, EXCLUDED_MARKETS

STEP = 300
WINDOWS = (5, 15, 30, 60)
LEVELS = (.03, .05, .10, .20)
STABLES = {"KRW-USDT", "KRW-USDC", "KRW-RLUSD", "KRW-DAI", "KRW-USDS"}

def study(m, f, start, split, end, btc):
    if f.empty:
        return [], []
    d = f.reindex(np.arange(start-4*3600, end, STEP))
    p, cash, vol, lo = (d[k] for k in ("trade_price","candle_acc_trade_price",
                                       "candle_acc_trade_volume","low_price"))
    valid = d.notna().all(axis=1)
    x = {}
    for w in WINDOWS:
        n = w//5
        x[f"ret_{w}"] = p/p.shift(n)-1
        x[f"cash_ratio_{w}"] = cash.rolling(n).mean()/cash.shift(n).rolling(3*n).mean()
        x[f"volatility_{w}"] = (p.pct_change(fill_method=None)**2).rolling(n).sum()**.5
        x[f"obv_{w}"] = (np.sign(p.diff())*vol).rolling(n).sum()/vol.rolling(n).sum()
        x[f"low_distance_{w}"] = p/lo.rolling(n).min()-1
        x[f"excess_{w}"] = x[f"ret_{w}"]-(btc/btc.shift(n)-1).reindex(d.index)
    x["support_rising"] = (lo.rolling(3).min() >= lo.shift(3).rolling(3).min()).astype(float)
    X = pd.DataFrame(x).replace([np.inf,-np.inf],np.nan)
    # Fixed rules are evaluated on all eligible anchors, not just winners.
    rules = {
        "cash_increase": X.cash_ratio_15>=1.5,
        "cash_and_obv": (X.cash_ratio_15>=1.5)&(X.obv_15>0),
        "low_setup": (X.cash_ratio_15>=1.5)&(X.obv_15>0)&(X.low_distance_30<=.015)&(X.support_rising==1),
        "down_risk": (X.cash_ratio_15>=1.5)&(X.obv_15<0)&(X.ret_15<0),
    }
    rows, stats = [], []
    for w in WINDOWS:
        n = w//5
        # Disjoint future windows per horizon. Anchor = completed candle close.
        r = p.shift(-n)/p-1
        complete = valid.rolling(n+1).sum().shift(-n)==n+1
        # Explicitly require complete pre-event history; missing candles are not filled.
        eligible = complete & (valid.rolling(49).sum()==49) & X[["cash_ratio_15","obv_15","low_distance_30","ret_15"]].notna().all(axis=1)
        for phase,a,b in (("train",start,split),("holdout",split,end)):
            anchor = d.index+STEP
            mask = eligible & (anchor>=a)&(anchor+w*60<=b)&(anchor%(w*60)==0)
            y = r[mask]
            for t in LEVELS:
                for direction, outcome in (("up",y>=t),("down",y<=-t)):
                    for name,rule in rules.items():
                        pred = rule.loc[y.index]
                        stats.append(dict(market=m,group="stable" if m in STABLES else "other",
                            phase=phase,window=w,threshold=t,direction=direction,rule=name,
                            n=int(len(y)),tp=int((pred&outcome).sum()),fp=int((pred&~outcome).sum()),
                            fn=int((~pred&outcome).sum()),tn=int((~pred&~outcome).sum())))
            # Store threshold >=3% events, and deterministic matched-time controls.
            # Different horizons can describe the same move; never pool their counts as independent.
            for ts,val in y.items():
                event = abs(val)>=.03
                if not event and (abs(val)>=.01 or (int(ts)//STEP)%12!=0):
                    continue
                features = {k:float(v) if pd.notna(v) else None for k,v in X.loc[ts].items()}
                # Following open is a proxy only, not observed executable ask.
                entry = d.opening_price.get(ts+STEP, np.nan)
                outcomes = {}
                for h in (24,48):
                    until = ts+h*3600
                    path = d.loc[ts+STEP:until]
                    if until+STEP>b or len(path)!=h*12 or not path.notna().all().all() or not np.isfinite(entry) or entry<=0:
                        outcomes[str(h)] = None
                    else:
                        factor = (1-SLIP)*(1-FEE)/((1+SLIP)*(1+FEE))
                        outcomes[str(h)] = {"net_close":float(path.trade_price.iloc[-1]/entry*factor-1),
                            "mfe":float(path.high_price.max()/entry*factor-1),
                            "mae":float(path.low_price.min()/entry*factor-1)}
                rows.append(dict(id=f"{m}:{int(ts)+STEP}:{w}",market=m,phase=phase,
                    group="stable" if m in STABLES else "other",anchor=int(ts)+STEP,
                    event_end=int(ts)+STEP+w*60,window=w,change=float(val),
                    label=("up" if val>0 else "down") if event else "flat_control",
                    features=features,outcomes=outcomes,trade_flow=None,spread=None,
                    news=None,causal_attribution="unknown"))
    return rows, stats

def self_test():
    idx=np.arange(0, 400*STEP, STEP)
    f=pd.DataFrame({k:100. for k in ("opening_price","high_price","low_price","trade_price",
                                    "candle_acc_trade_price","candle_acc_trade_volume")},index=idx)
    f.loc[idx[100]:idx[149],"trade_price"]=105.
    f.loc[idx[150]:,"trade_price"]=95.
    rows,stats=study("KRW-TEST",f,49*STEP,250*STEP,400*STEP,f.trade_price)
    assert any(r["label"]=="up" for r in rows)
    assert any(r["label"]=="down" for r in rows)
    assert len({r["id"] for r in rows})==len(rows)
    assert all(s["n"]==s["tp"]+s["fp"]+s["fn"]+s["tn"] for s in stats)
    assert all(r["event_end"]<= (250*STEP if r["phase"]=="train" else 400*STEP) for r in rows)
    json.dumps(rows,allow_nan=False)
    print("synthetic event checks passed")

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--self-test",action="store_true")
    p.add_argument("--days",type=int,default=90)
    p.add_argument("--end",type=int)
    p.add_argument("--offset",type=int,default=0)
    p.add_argument("--limit",type=int,default=8)
    args=p.parse_args()
    if args.self_test:
        self_test()
        return
    if not args.end or not 7<=args.days<=90 or not 1<=args.limit<=8 or args.offset<0:
        p.error("end required; days 7..90, limit 1..8, offset >=0")
    end=args.end//STEP*STEP
    start=end-args.days*86400
    split=end-max(2,args.days//5)*86400
    markets=sorted({x["market"] for x in get("/market/all") if x["market"].startswith("KRW-") and x["market"] not in EXCLUDED_MARKETS})
    chosen=markets[args.offset:args.offset+args.limit]
    btc=fetch("KRW-BTC",start-4*3600,end).trade_price
    btc=btc.reindex(np.arange(start-4*3600,end,STEP))
    root=Path("historical_results/event_study")
    root.mkdir(parents=True,exist_ok=True)
    prefix=root/f"{end}-{args.days}d-{args.offset}"
    stats=[]; errors={}; counts={}
    with Path(str(prefix)+"-events.jsonl").open("w",encoding="utf-8") as out:
        for m in chosen:
            try:
                f=fetch(m,start-4*3600,end)
                rows,s=study(m,f,start,split,end,btc)
                for row in rows:
                    out.write(json.dumps(row,allow_nan=False)+"\n")
                stats.extend(s)
                counts[m]={"bars":len(f),"events_and_controls":len(rows)}
            except Exception as exc:
                errors[m]=str(exc)
            print(m,counts.get(m),errors.get(m),flush=True)
    report=dict(version="event-study-v1",start=start,split=split,end=end,universe=len(markets),
                selected=chosen,counts=counts,errors=errors,stats=stats,fee_each_side=FEE,
                slippage_each_side=SLIP,limitations=["currently listed markets; survivorship bias",
                "5-minute candles only; 1/3-minute, actual historical spread/flow and news not observed",
                "per-horizon disjoint windows; cross-horizon dependence",
                "fixed rules; no automatic strategy changes","close returns and next-open fill proxies, not guaranteed fills"])
    Path(str(prefix)+"-summary.json").write_text(json.dumps(report,allow_nan=False),encoding="utf-8")
    if errors:
        raise SystemExit("partial research; inspect errors")

if __name__=="__main__":
    main()
