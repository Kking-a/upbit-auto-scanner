"""PC research pilot: public market data only; no orders, tokens, or Telegram."""
import argparse
import asyncio
import gzip
import json
import math
import os
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import requests
from websockets.asyncio.client import connect

WS = "wss://api.upbit.com/websocket/v1"
MARKETS = "https://api.upbit.com/v1/market/all"
EXCLUDED = {"KRW-BTT", "KRW-THETA", "KRW-SNT"}
LIMIT = 10_000_000_000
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

def store(record):
    ROOT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    path = ROOT / ("summary-" + stamp + ".jsonl.gz")
    payload = gzip.compress((json.dumps(record, separators=(",", ":"), allow_nan=False)+"\n").encode())
    files = sorted(ROOT.glob("summary-*.jsonl.gz"))
    size = sum(f.stat().st_size for f in files)
    for f in files:
        if size + len(payload) <= LIMIT:
            break
        if f != path:
            n = f.stat().st_size
            f.unlink()
            size -= n
    if size + len(payload) > LIMIT:
        raise OSError("Research disk limit reached; recording stopped.")
    with path.open("ab") as out:
        out.write(payload)

async def run(seconds):
    codes = await asyncio.to_thread(markets)
    if not codes:
        raise RuntimeError("No eligible KRW markets")
    print(f"Research only | {len(codes)} markets | {ROOT}", flush=True)
    allowed = set(codes)
    deadline = time.monotonic() + seconds if seconds else float("inf")
    total = 0
    retry = 2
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
                        print(f"Saved | active={len(rows)} | received={total}", flush=True)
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
    args = parser.parse_args()
    try:
        asyncio.run(run(args.seconds))
    except KeyboardInterrupt:
        print("Stopped.")
