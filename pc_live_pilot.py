"""PC research pilot: public market data only; no orders, tokens, or Telegram."""
import argparse
import asyncio
import gzip
import json
import math
import os
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

import requests
import indicator_research as ind
import thin_book_research as thin
from websockets.asyncio.client import connect

WS = "wss://api.upbit.com/websocket/v1"
MARKETS = "https://api.upbit.com/v1/market/all"
EXCLUDED = {"KRW-BTT", "KRW-THETA", "KRW-SNT"}
from research_v1 import STABLE as MARKET_ONLY
LIMIT = 2_000_000_000
EVENT_LIMIT = 1_000_000_000
SUMMARY_DAYS = 7
FEE = .0005
STEP = 10
ROOT = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "UpbitResearch" / "live"

def markets():
    r = requests.get(MARKETS, params={"is_details": "true"}, timeout=15)
    r.raise_for_status()
    return sorted(x["market"] for x in r.json()
                  if x["market"].startswith("KRW-") and x["market"] not in EXCLUDED
                  and x.get("market_warning") != "CAUTION"
                  and not (x.get("market_event") or {}).get("warning", False))

def fresh():
    return {"n": 0, "buy_krw": 0.0, "sell_krw": 0.0, "o": None,
            "h": None, "l": None, "c": None, "book_n": 0,
            "bid": None, "ask": None, "max_spread": None,
            "bid_depth_krw": None, "ask_depth_krw": None,
            "bid_size":None,"ask_size":None,"volume":0.0,"volume_bins":{},
            "large_buy_krw": 0.0, "large_sell_krw": 0.0, "large_buy_n": 0, "large_sell_n": 0}

def positive(x):
    return isinstance(x, (int, float)) and math.isfinite(x) and x > 0

def ingest(rows, d):
    m = d.get("code")
    if not m:
        return False
    if d.get("type") == "trade":
        p, v, side = d.get("trade_price"), d.get("trade_volume"), d.get("ask_bid")
        if not (positive(p) and positive(v) and side in ("BID", "ASK")):
            return False
        a = rows[m]
        a["n"] += 1
        a["volume"]+=v
        k=str(ind.price_bin(p)); bins=a["volume_bins"]
        bins[k]=bins.get(k,0)+v
        a["buy_krw" if side == "BID" else "sell_krw"] += p * v
        if p*v>=1_000_000:
            key="large_buy" if side=="BID" else "large_sell"
            a[key+"_krw"]+=p*v; a[key+"_n"]+=1
        if a["o"] is None:
            a["o"] = a["h"] = a["l"] = p
        a["h"] = max(a["h"], p)
        a["l"] = min(a["l"], p)
        a["c"] = p
        return True
    if d.get("type") == "orderbook":
        u = d.get("orderbook_units") or []
        if not u:
            return False
        bid, ask = u[0].get("bid_price"), u[0].get("ask_price")
        if not (positive(bid) and positive(ask) and bid <= ask):
            return False
        a = rows[m]
        a["book_n"] += 1
        a["bid"], a["ask"] = bid, ask
        a["bid_size"],a["ask_size"]=u[0].get("bid_size"),u[0].get("ask_size")
        spread = (ask-bid)/((ask+bid)/2)
        a["max_spread"] = max(a["max_spread"] or 0, spread)
        a["bid_depth_krw"] = sum(x["bid_price"]*x["bid_size"] for x in u[:5])
        a["ask_depth_krw"] = sum(x["ask_price"]*x["ask_size"] for x in u[:5])
        a.update(thin.depth_cost(u))
        return True
    return False

def archive(f):
    folder=f.parent.parent/"archive"
    folder.mkdir(parents=True,exist_ok=True)
    f.rename(folder/(str(time.time_ns())+"-"+f.name))

def store(record, kind="summary"):
    ROOT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    path = ROOT / (kind + "-" + stamp + ".jsonl.gz")
    payload = gzip.compress((json.dumps(record, separators=(",", ":"), allow_nan=False)+"\n").encode())
    files = sorted(ROOT.glob(kind + "-*.jsonl.gz"))
    limit = LIMIT if kind == "summary" else EVENT_LIMIT
    if kind == "summary":
        cutoff = time.time() - SUMMARY_DAYS*86400
        for f in files[:]:
            if f != path and datetime.strptime(f.name[8:16], "%Y%m%d").replace(tzinfo=timezone.utc).timestamp()+86400 < cutoff:
                archive(f)
                files.remove(f)
    size = sum(f.stat().st_size for f in files)
    for f in files:
        if size + len(payload) <= limit:
            break
        if f != path:
            n = f.stat().st_size
            archive(f)
            size -= n
    if size + len(payload) > limit:
        raise OSError("Research disk limit reached; recording stopped.")
    with path.open("ab") as out:
        out.write(payload)


WINDOWS=(60,300,900,1800,3600)
PRE_LABELS=("prebreakout_flow","prebreakout_depth","prebreakout_compression",
            "persistent_buy_flow","ask_depth_refill_proxy","drawdown_recovery_proxy")

def window_features(history,now,seconds):
    # Only observations already available at this timestamp; missing windows stay missing.
    current=[x for x in history if 0<=now-x["at"]<seconds]
    previous=[x for x in history if seconds<=now-x["at"]<2*seconds]
    expected=seconds/STEP
    if len(current)<.8*expected or len(previous)<.8*expected: return None
    if now-current[-1]["at"]>STEP*1.5 or current[-1]["at"]-current[0]["at"]<seconds*.7: return None
    def total(xs,k): return sum(x.get(k,0) or 0 for x in xs)
    cash=total(current,"cash"); oldcash=total(previous,"cash")
    buy=total(current,"buy_cash"); oldbuy=total(previous,"buy_cash")
    mid=current[-1]["mid"]; lo=min(x["mid"] for x in current); hi=max(x["mid"] for x in current)
    old_depth=[x for x in previous if positive(x.get("ask_depth")) and positive(x.get("bid_depth"))]
    new_depth=[x for x in current if positive(x.get("ask_depth")) and positive(x.get("bid_depth"))]
    depth={}
    if len(old_depth)>=.8*expected and len(new_depth)>=.8*expected:
        ob=total(old_depth,"bid_depth")/len(old_depth); oa=total(old_depth,"ask_depth")/len(old_depth)
        nb=total(new_depth,"bid_depth")/len(new_depth); na=total(new_depth,"ask_depth")/len(new_depth)
        depth={"bid_change":nb/ob-1,"ask_change":na/oa-1,"imbalance":(nb-na)/(nb+na)}
    oldrange=max(x["mid"] for x in previous)/min(x["mid"] for x in previous)-1
    extra={}
    # Compare three non-overlapping chronological subwindows with minimum coverage.
    thirds=[[x for x in current if i*seconds/3<=now-x["at"]<(i+1)*seconds/3] for i in range(3)]
    if all(len(w)>=.7*expected/3 and total(w,"cash")>0 for w in thirds):
        extra["buy_min_thirds"]=min(total(w,"buy_cash")/total(w,"cash") for w in thirds)
    # A depth replenishment proxy only: changes may be cancellation, repricing or new orders.
    if len(new_depth)>=.8*expected and new_depth[0]["ask_depth"]>0:
        first=new_depth[0]["ask_depth"]
        trough=min(range(len(new_depth)),key=lambda i:new_depth[i]["ask_depth"])
        low_depth=new_depth[trough]["ask_depth"]
        if 0<trough<len(new_depth)-1 and low_depth<=.8*first:
            extra["ask_refill_fraction"]=(new_depth[-1]["ask_depth"]-low_depth)/(first-low_depth)
    peak_idx=max(range(len(current)),key=lambda i:current[i]["mid"])
    if peak_idx<len(current)-1:
        peak=current[peak_idx]["mid"]; trough=min(x["mid"] for x in current[peak_idx+1:])
        if trough/peak-1<=-.01:
            extra["recovery_fraction"]=(mid-trough)/(peak-trough)
    # Separate research indicators from the existing signal and entry rules.
    if seconds==300:
        extra["cvd_ratio"]=(2*buy-cash)/cash if cash>0 else None
        extra["cvd_price_move"]=mid/current[0]["mid"]-1
        ofis=[ind.sampled_ofi(p,c) for p,c in zip(current,current[1:]) if 0<c["at"]-p["at"]<=STEP*1.5]
        valid_ofi=[x for x in ofis if x is not None]
        if len(valid_ofi)>=.7*expected: extra["ofi_norm"]=sum(valid_ofi)/len(valid_ofi)
        bins={}
        for x in current:
            for k,v in x.get("volume_bins",{}).items(): bins[k]=bins.get(k,0)+v
        extra["profile_poc_distance"]=ind.profile_distance(bins,mid)
        # ATR and bands on completed 10-second trade bars, separately from server 5m candles.
        bars=[x for x in history if 0<=now-x["at"]<=400][-40:]
        if len(bars)>=40 and all(0<c["at"]-p["at"]<=STEP*1.5 for p,c in zip(bars,bars[1:])) and all(
                all(ind.number(x.get(k)) and x[k]>0 for k in ("trade_close","trade_high","trade_low"))
                and ind.number(x.get("volume")) for x in bars):
            extra.update(ind.candle_features([x["trade_close"] for x in bars],[x["trade_high"] for x in bars],
                    [x["trade_low"] for x in bars],[x["volume"] for x in bars]))
    return dict(move=mid/current[0]["mid"]-1,range=hi/lo-1,old_range=oldrange,
        cash=cash,cash_ratio=(cash/len(current))/(oldcash/len(previous)) if oldcash>0 else None,
        buy=buy/cash if cash else None,old_buy=oldbuy/oldcash if oldcash else None,
        large_buy=total(current,"large_buy"),large_sell=total(current,"large_sell"),
        large_buy_n=total(current,"large_buy_n"),large_sell_n=total(current,"large_sell_n"),
        trades=total(current,"n"),spread=current[-1]["spread"],**depth,**extra)

def prebreakout_labels(features):
    f=features.get("300") or {}; slow=features.get("900") or {}
    if not (positive(f.get("cash_ratio")) and positive(f.get("buy")) and f.get("cash",0)>=3_000_000
            and f.get("trades",0)>=20 and 0<=f.get("spread",1)<=.004
            and -.005<=f.get("move",1)<=.02 and f.get("range",1)<=.04): return []
    labels=[]
    if f["cash_ratio"]>=1.5 and f["buy"]>=.60 and f.get("old_buy") is not None and f["buy"]-f["old_buy"]>=.12:
        labels.append("prebreakout_flow")
    # Depth change is only a proxy; cancellation and actual wall consumption cannot be distinguished here.
    if f["buy"]>=.60 and f.get("ask_change",0)<=-.20 and f.get("bid_change",0)>=.10 and f.get("imbalance",-1)>=.10:
        labels.append("prebreakout_depth")
    if slow and slow.get("old_range",0)>0 and slow["range"]<=slow["old_range"]*.65 and f["cash_ratio"]>=1.3 and f["buy"]>=.55:
        labels.append("prebreakout_compression")
    if f.get("buy_min_thirds",-1)>=.60:
        labels.append("persistent_buy_flow")
    if f.get("ask_refill_fraction",-1)>=.8:
        labels.append("ask_depth_refill_proxy")
    if f.get("recovery_fraction",-1)>=.5:
        labels.append("drawdown_recovery_proxy")
    return labels

class PreShockStudy:
    """Prospective minute snapshots; later shocks compare strictly earlier features."""
    def __init__(self):
        self.hist=defaultdict(lambda:deque(maxlen=730))
        self.baselines=defaultdict(lambda:deque(maxlen=70))
        self.bucket={}
        self.shocks={}
        self.signals={}
    def update(self,m,q,market_median=None):
        now=q["at"]; hist=self.hist[m]; hist.append(q)
        if self.bucket.get(m)==int(now//60): return [],[],None
        self.bucket[m]=int(now//60)
        features={str(h):f for h in WINDOWS if (f:=window_features(hist,now,h)) is not None}
        labels=prebreakout_labels(features)
        f=features.get("300")
        if f is not None:
            if market_median is not None: f["relative_strength"]=f["move"]-market_median
            f["indicator_flags"]=ind.flags(f)
        baselines=self.baselines[m]; events=[]
        for h in WINDOWS:
            prior=[x for x in baselines if abs(now-x["at"]-h)<=35]
            if not prior: continue
            base=min(prior,key=lambda x:abs(now-x["at"]-h))
            move=q["mid"]/base["mid"]-1
            # Independent fixed-cadence controls include all directions, no alert filter.
            flags=(base["features"].get("300") or {}).get("indicator_flags")
            if flags is not None and int(base["at"]//60)%15==0:
                events.append(dict(kind="indicator_endpoint",m=m,at=now,baseline_at=base["at"],
                    horizon_sec=h,net=q["bid"]*(1-FEE)/(base["ask"]*(1+FEE))-1,
                    flags=flags,version=ind.VERSION))
            # Include neutral comparison windows on a fixed 15-minute baseline cadence.
            direction="up" if move>=.03 else "down" if move<=-.03 else "neutral"
            key=(m,h,direction)
            if direction=="neutral":
                if int(base["at"]//60)%15!=0: continue
            elif now-self.shocks.get(key,-1e12)<max(300,h): continue
            self.shocks[key]=now
            events.append(dict(kind="shock_audit",m=m,at=now,baseline_at=base["at"],horizon_sec=h,
                direction=direction,move=move,net=q["bid"]*(1-FEE)/(base["ask"]*(1+FEE))-1,
                baseline_labels=base["labels"],baseline_features=base["features"]))
        baselines.append(dict(at=now,mid=q["mid"],ask=q["ask"],labels=labels,features=features))
        # A continuing signal is not a new event; allow a new episode after conditions disappear.
        prior_labels=self.signals.get(m,set()); new=set(labels)-prior_labels; self.signals[m]=set(labels)
        return events,sorted(new),features

def reversal_trial(key, at, q, labels):
    # Research only: fixed net thresholds, not a recommendation or a fill.
    value=q["bid"]*(1-FEE)/(q["ask"]*(1+FEE))-1
    return dict(id=key,at=at,ask=q["ask"],labels=labels,done=set(),
                max_net=value,min_net=value,last_at=at,gap=False,
                t1_at=None,t2_at=None,stop_at=None)

def reversal_path(p, q):
    at=q["at"]
    if at<=p["last_at"]: return
    if at-p["last_at"]>STEP*1.5: p["gap"]=True
    value=q["bid"]*(1-FEE)/(p["ask"]*(1+FEE))-1
    p["max_net"]=max(p["max_net"],value)
    p["min_net"]=min(p["min_net"],value)
    for key,hit in (("t1_at",value>=.03),("t2_at",value>=.05),("stop_at",value<=-.02)):
        if hit and p[key] is None: p[key]=at
    p["last_at"]=at

def reversal_result(p):
    # Observed sampled bid path only; gaps invalidate target-first inference.
    stop=p["stop_at"]
    def first(key):
        t=p[key]
        if p["gap"]: return "unknown_gap"
        if t is None and stop is None: return "neither"
        return "target" if t is not None and (stop is None or t<stop) else "stop"
    return dict(max_net=p["max_net"],min_net=p["min_net"],gap=p["gap"],
                t1_first=first("t1_at"),t2_first=first("t2_at"),
                t1_at=p["t1_at"],t2_at=p["t2_at"],stop_at=stop)

class Study:
    """Observation-only hypotheses; every outcome uses later bid and baseline ask."""
    def __init__(self):
        self.hist = defaultdict(lambda: deque(maxlen=40))
        self.pending = defaultdict(list)
        self.last = {}
        self.ready = {}
        self.pre_shock=PreShockStudy()
    def batch(self, rows, end, complete=True):
        records = []
        if not complete:
            return records
        market_moves=[]
        for m,a in rows.items():
            if m in MARKET_ONLY or m in EXCLUDED or not (positive(a.get("bid")) and positive(a.get("ask"))): continue
            h=self.pre_shock.hist.get(m,())
            old=[x for x in h if 285<=end-x["at"]<=315]
            if old: market_moves.append(((a["bid"]+a["ask"])/2)/min(old,key=lambda x:abs(end-x["at"]-300))["mid"]-1)
        eligible=len(set(rows)-MARKET_ONLY-EXCLUDED)
        median=sorted(market_moves)[len(market_moves)//2] if eligible and len(market_moves)>=.70*eligible else None
        for m, a in rows.items():
            if m in MARKET_ONLY: continue  # Raw summary still retains these markets.
            if not (positive(a.get("bid")) and positive(a.get("ask")) and a["book_n"]):
                continue
            mid = (a["bid"]+a["ask"])/2
            cash = a["buy_krw"] + a["sell_krw"]
            buy = a["buy_krw"]/cash if cash else None
            q = {"at":end,"mid":mid,"ask":a["ask"],"bid":a["bid"],"cash":cash,
                 "buy":buy,"n":a["n"],"spread":(a["ask"]-a["bid"])/mid,
                 "bid_depth":a["bid_depth_krw"],"ask_depth":a["ask_depth_krw"],
                 "bid_size":a.get("bid_size"),"ask_size":a.get("ask_size"),"volume":a.get("volume",0),
                 "trade_close":a.get("c"),"trade_high":a.get("h"),"trade_low":a.get("l"),
                 "volume_bins":a.get("volume_bins",{}),
                 "buy_cash":a["buy_krw"],"large_buy":a.get("large_buy_krw",0),"large_sell":a.get("large_sell_krw",0),
                 "large_buy_n":a.get("large_buy_n",0),"large_sell_n":a.get("large_sell_n",0)}
            q.update({k:a.get(k) for k in ("ask_cost_1pct","ask_cost_3pct","ask_cost_5pct","bid_cost_1pct")})
            shock_events,pre_labels,pre_features=self.pre_shock.update(m,q,median)
            records.extend(shock_events)
            if pre_labels:
                key=uuid.uuid4().hex
                records.append(dict(kind="observation",id=key,m=m,at=end,labels=pre_labels,
                    quote=q,prebreakout_features=pre_features,move=(pre_features.get("300") or {}).get("move",0)))
                self.pending[m].append(reversal_trial(key,end,q,pre_labels))
            hist = self.hist[m]
            prior = [x for x in hist if 0 < end-x["at"] <= 330]
            # Forward outcomes, with missing observations explicitly left missing.
            still = []
            for p in self.pending[m]:
                elapsed = end-p["at"]
                if elapsed<=3625: reversal_path(p,q)
                for h in (60,300,900,1800,3600):
                    if h not in p["done"] and elapsed >= h:
                        p["done"].add(h)
                        ret = q["bid"]*(1-FEE)/(p["ask"]*(1+FEE))-1 if elapsed-h <= 25 else None
                        records.append({"kind":"outcome","id":p["id"],"m":m,"at":end,
                            "horizon_sec":h,"actual_sec":round(elapsed,1),"net":ret,
                            "labels":p["labels"],"path":reversal_result(p) if ret is not None else None})
                if len(p["done"]) < 5:
                    still.append(p)
            self.pending[m] = still
            # Compare adjacent 1-minute windows; avoid signals during warm-up/gaps.
            recent = [x for x in prior if end-x["at"] < 60]+[q]
            older = [x for x in prior if 60 <= end-x["at"] <= 120]
            if len(recent)>=5 and len(older)>=5 and recent[-1]["at"]-recent[0]["at"]>=38:
                def ratio(w):
                    valid=[x for x in w if x["buy"] is not None]
                    total=sum(x["cash"] for x in valid)
                    return sum(x["buy"]*x["cash"] for x in valid)/total if total else None
                new_buy, old_buy = ratio(recent), ratio(older)
                now_cash = sum(x["cash"] for x in recent)/len(recent)
                old_cash = sum(x["cash"] for x in older)/len(older)
                volume_ratio = now_cash/old_cash if old_cash>0 else None
                move = mid/recent[0]["mid"]-1
                low = min(x["mid"] for x in recent+older)
                near = mid/low-1 <= .025
                labels = []
                if new_buy is not None and old_buy is not None and now_cash>=100000 and sum(x["n"] for x in recent)>=10:
                    if near and move>=-.003 and new_buy>=.5 and new_buy-old_buy>=.15:
                        labels.append("buy_flow_reversal")
                    if near and move>=-.003 and new_buy<=.35 and volume_ratio is not None and volume_ratio>=1.3:
                        labels.append("sell_pressure_resilience_proxy")
                    if near and 0<=move<=.02 and volume_ratio is not None and volume_ratio>=1.5 and new_buy>=.5:
                        labels.append("early_volume_turn")
                if move>=.03: labels.append("up3_short_window")
                if move<=-.03: labels.append("down3_short_window")
                # Matched-time neutral observations provide a comparison group.
                if not labels and int(end//900)!=self.last.get((m,"control_bucket")):
                    labels=["control"]
                    self.last[(m,"control_bucket")]=int(end//900)
                labels=[l for l in labels if end-self.last.get((m,l),-1e12)>=300]
                # Independent, prospective entry-condition episodes. Ordinary research
                # sampling remains unchanged; re-arm after two nonqualifying windows.
                spread=q["spread"]
                quality=(new_buy is not None and new_buy>=.65 and now_cash>=100000
                         and sum(x["n"] for x in recent)>=15 and spread<=.003
                         and volume_ratio is not None and volume_ratio>=1.5)
                early_ready=bool(quality and near and -.003<=move<=.02
                                 and old_buy is not None and new_buy-old_buy>=.15)
                long_prior=[x for x in prior if 120<=end-x["at"]<=330]
                high=max(x["mid"] for x in recent+older)
                base=long_prior[0]["mid"] if long_prior else mid
                recent_low=min(x["mid"] for x in recent)
                stop=recent_low*.995
                risk=1-stop*(1-FEE)/(q["ask"]*(1+FEE))
                breakout_ready=bool(quality and long_prior and .03<=mid/base-1<=.15
                    and -.003<=move<=.025 and mid>=high*.99 and mid>recent_low
                    and volume_ratio>=2 and new_buy>=.70 and 0<risk<=.025)
                # Independent low-activity, thin-offer research; preserve all legacy signals.
                depth_features=thin.early_candidate(recent,older,prior)
                depth_state=self.ready.setdefault((m,thin.LABEL),{"armed":True,"miss":0,"last":-1e12})
                if depth_features is None:
                    depth_state["miss"]+=1
                    if depth_state["miss"]>=2: depth_state["armed"]=True
                else:
                    depth_state["miss"]=0
                    if depth_state["armed"] and end-depth_state["last"]>=300:
                        key=uuid.uuid4().hex
                        records.append(dict(kind="observation",id=key,m=m,at=end,labels=[thin.LABEL],
                            quote=q,thin_features=depth_features,entry_episodes=[thin.LABEL]))
                        self.pending[m].append(reversal_trial(key,end,q,[thin.LABEL]))
                        depth_state.update(armed=False,last=end)
                entry_episodes=[]
                for name,ready in (("early_entry_ready",early_ready),("breakout_continuation",breakout_ready)):
                    state=self.ready.setdefault((m,name),{"armed":True,"miss":0,"last":-1e12})
                    if not ready:
                        state["miss"]+=1
                        if state["miss"]>=2: state["armed"]=True
                        continue
                    state["miss"]=0
                    if state["armed"] and end-state["last"]>=60:
                        labels.append(name); entry_episodes.append(name)
                        state.update(armed=False,last=end)
                labels=list(dict.fromkeys(labels))
                if labels:
                    for l in labels: self.last[(m,l)]=end
                    key=uuid.uuid4().hex
                    records.append({"kind":"observation","id":key,"m":m,"at":end,"labels":labels,
                        "quote":q,"recent_buy":new_buy,"previous_buy":old_buy,"cash_ratio":volume_ratio,
                        "move":move,"low_proxy":low,"context":recent+older,
                        "entry_episodes":entry_episodes,"recent_support":recent_low,"breakout_move":mid/base-1})
                    self.pending[m].append(reversal_trial(key,end,q,labels))
            hist.append(q)
        # Expire inactive market tracking even when no more quotes arrive.
        for m, ps in list(self.pending.items()):
            expired=[p for p in ps if end-p["at"]>3630]
            for p in expired:
                for h in (60,300,900,1800,3600):
                    if h not in p["done"]:
                        records.append({"kind":"outcome","id":p["id"],"m":m,"at":end,
                            "horizon_sec":h,"net":None,"labels":p["labels"]})
            self.pending[m]=[p for p in ps if end-p["at"]<=3630]
        return records

def selftest():
    thin.selftest()
    p=reversal_trial("test",0,{"ask":100,"bid":99.9},["buy_flow_reversal"])
    reversal_path(p,{"at":10,"bid":104})
    reversal_path(p,{"at":20,"bid":97})
    result=reversal_result(p)
    assert result["t1_first"]=="target" and result["t2_first"]=="stop"
    assert result["max_net"]>.03 and result["min_net"]<-.02
    reversal_path(p,{"at":50,"bid":106})
    assert reversal_result(p)["t1_first"]=="unknown_gap"
    f={'cash_ratio':2,'buy':.7,'cash':4_000_000,'trades':30,'spread':.001,'move':.01,'range':.03,'buy_min_thirds':.61,'ask_refill_fraction':.9,'recovery_fraction':.6}
    assert {'persistent_buy_flow','ask_depth_refill_proxy','drawdown_recovery_proxy'}<=set(prebreakout_labels({'300':f}))
    assert 'persistent_buy_flow' not in prebreakout_labels({'300':dict(f,buy_min_thirds=.4)})
    a=fresh()
    a.update(n=10,buy_krw=200000,sell_krw=800000,book_n=1,
             bid=99.9,ask=100.1,bid_depth_krw=500000,ask_depth_krw=500000)
    study=Study()
    for i in range(12):
        study.batch({"KRW-TEST":a},1000+i*10)
    b=dict(a,buy_krw=800000,sell_krw=200000,bid=100.9,ask=101.1)
    records=[]
    for i in range(12,19): records+=study.batch({"KRW-TEST":b},1000+i*10)
    assert any("buy_flow_reversal" in p.get("labels",[]) and p["kind"]=="observation" for p in records)
    assert study.batch({"KRW-TEST":b},1190,False)==[]
    stable=Study()
    assert all(not stable.batch({"KRW-RLUSD":a},2000+i*10) for i in range(30))
    assert not stable.pending
    # Verify strictly earlier features, missing windows, and neutral/shock labels.
    hist=[dict(at=i*10,mid=100,ask=100.1,bid=99.9,cash=100000,buy_cash=60000,n=5,spread=.002,bid_depth=100000,ask_depth=100000) for i in range(120)]
    assert window_features(hist,1190,300)["buy"]==.6
    assert window_features(hist[-5:],1190,300) is None
    sh=PreShockStudy(); audit=[]
    for i,x in enumerate(hist):
        x=dict(x,mid=104 if i>=90 else 100,ask=104.1 if i>=90 else 100.1,bid=103.9 if i>=90 else 99.9)
        events,_,_=sh.update("KRW-TEST",x); audit.extend(events)
    assert any(x["direction"]=="up" and x["baseline_at"]<x["at"] for x in audit)
    print("Research self-test OK")

async def run(seconds):
    codes = await asyncio.to_thread(markets)
    if not codes:
        raise RuntimeError("No eligible KRW markets")
    print(f"Research only | {len(codes)} markets | {ROOT}", flush=True)
    allowed = set(codes)
    deadline = time.monotonic() + seconds if seconds else float("inf")
    total = 0
    retry = 2
    study = Study()
    while time.monotonic() < deadline:
        session = uuid.uuid4().hex
        rows = defaultdict(fresh)
        start = time.time()
        next_flush = time.monotonic() + STEP
        try:
            async with connect(WS, open_timeout=15, ping_interval=20, ping_timeout=20,
                               max_queue=256) as ws:
                await ws.send(json.dumps([{"ticket": session},
                    {"type": "trade", "codes": codes, "is_only_realtime": True},
                    {"type": "orderbook", "codes": codes, "is_only_realtime": True}]))
                print("Connected; subscribed to trade and orderbook.", flush=True)
                start = time.time()
                next_flush = time.monotonic() + STEP
                while time.monotonic() < deadline:
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=max(.001, min(next_flush, deadline)-time.monotonic()))
                        d = json.loads(msg)
                        if "error" in d:
                            raise RuntimeError(str(d["error"]))
                        field="trade_timestamp" if d.get("type")=="trade" else "timestamp"
                        stamp=d.get(field)
                        if (d.get("code") in allowed and isinstance(stamp,(int,float))
                            and -2<=time.time()-stamp/1000<=15 and ingest(rows, d)):
                            total += 1
                            retry = 2
                    except asyncio.TimeoutError:
                        pass
                    if time.monotonic() >= next_flush or time.monotonic() >= deadline:
                        end = time.time()
                        await asyncio.to_thread(store, {"version": "pc-pilot-v1", "session": session,
                            "start": start, "end": end, "complete": end-start >= STEP-.5,
                            "subscribed": len(codes), "rows": dict(rows)})
                        events = study.batch(rows,end,end-start>=STEP-.5 and end-start<=STEP+5)
                        if events:
                            await asyncio.to_thread(store, {"version":"pc-research-v2","at":end,"records":events}, "events")
                        print(f"Saved | active={len(rows)} | received={total} | research={len(events)}", flush=True)
                        rows = defaultdict(fresh)
                        start = end
                        next_flush = time.monotonic() + STEP
        except OSError as e:
            if "disk limit" in str(e).lower() or getattr(e, "errno", None) == 28:
                raise
            print(f"Connection interrupted: {type(e).__name__}; retrying.", flush=True)
        except Exception as e:
            print(f"Connection interrupted: {type(e).__name__}: {e}; retrying.", flush=True)
        if time.monotonic() < deadline:
            if rows:
                await asyncio.to_thread(store, {"version": "pc-pilot-v1", "session": session,
                    "start": start, "end": time.time(), "complete": False, "subscribed": len(codes),
                    "rows": dict(rows)})
            await asyncio.sleep(min(retry, max(0, deadline-time.monotonic())))
            retry = min(60, retry*2)
    print(f"Finished | total received={total}", flush=True)
    if not total:
        raise RuntimeError("No market messages received")

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=60, help="0 = continuous")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    try:
        if args.self_test:
            selftest()
        else:
            asyncio.run(run(args.seconds))
    except KeyboardInterrupt:
        print("Stopped.")
