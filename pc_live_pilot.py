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
from websockets.asyncio.client import connect

WS = "wss://api.upbit.com/websocket/v1"
MARKETS = "https://api.upbit.com/v1/market/all"
EXCLUDED = {"KRW-BTT", "KRW-THETA", "KRW-SNT"}
MARKET_ONLY = {"KRW-USDT","KRW-USDC","KRW-RLUSD","KRW-DAI","KRW-USDS"}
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
            "bid_depth_krw": None, "ask_depth_krw": None}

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
        a["buy_krw" if side == "BID" else "sell_krw"] += p * v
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
        spread = (ask-bid)/((ask+bid)/2)
        a["max_spread"] = max(a["max_spread"] or 0, spread)
        a["bid_depth_krw"] = sum(x["bid_price"]*x["bid_size"] for x in u[:5])
        a["ask_depth_krw"] = sum(x["ask_price"]*x["ask_size"] for x in u[:5])
        return True
    return False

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
                f.unlink()
                files.remove(f)
    size = sum(f.stat().st_size for f in files)
    for f in files:
        if size + len(payload) <= limit:
            break
        if f != path:
            n = f.stat().st_size
            f.unlink()
            size -= n
    if size + len(payload) > limit:
        raise OSError("Research disk limit reached; recording stopped.")
    with path.open("ab") as out:
        out.write(payload)


class Study:
    """Observation-only hypotheses; every outcome uses later bid and baseline ask."""
    def __init__(self):
        self.hist = defaultdict(lambda: deque(maxlen=40))
        self.pending = defaultdict(list)
        self.last = {}
        self.ready = {}
    def batch(self, rows, end, complete=True):
        records = []
        if not complete:
            return records
        for m, a in rows.items():
            if m in MARKET_ONLY: continue  # Raw summary still retains these markets.
            if not (positive(a.get("bid")) and positive(a.get("ask")) and a["book_n"]):
                continue
            mid = (a["bid"]+a["ask"])/2
            cash = a["buy_krw"] + a["sell_krw"]
            buy = a["buy_krw"]/cash if cash else None
            q = {"at":end,"mid":mid,"ask":a["ask"],"bid":a["bid"],"cash":cash,
                 "buy":buy,"n":a["n"],"spread":(a["ask"]-a["bid"])/mid,
                 "bid_depth":a["bid_depth_krw"],"ask_depth":a["ask_depth_krw"]}
            hist = self.hist[m]
            prior = [x for x in hist if 0 < end-x["at"] <= 330]
            # Forward outcomes, with missing observations explicitly left missing.
            still = []
            for p in self.pending[m]:
                elapsed = end-p["at"]
                for h in (60,300,900,1800,3600):
                    if h not in p["done"] and elapsed >= h:
                        p["done"].add(h)
                        ret = q["bid"]*(1-FEE)/(p["ask"]*(1+FEE))-1 if elapsed-h <= 25 else None
                        records.append({"kind":"outcome","id":p["id"],"m":m,"at":end,
                            "horizon_sec":h,"actual_sec":round(elapsed,1),"net":ret,
                            "labels":p["labels"]})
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
                    self.pending[m].append({"id":key,"at":end,"ask":q["ask"],"labels":labels,"done":set()})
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
                        if d.get("code") in allowed and ingest(rows, d):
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
