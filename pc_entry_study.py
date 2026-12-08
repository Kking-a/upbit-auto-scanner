"""Replay retained PC summaries. Paper research only, no network or orders."""
import argparse
import gzip
import json
import math
import os
import time
import sqlite3
from collections import defaultdict, deque
from pathlib import Path
from statistics import median

ROOT = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "UpbitResearch"
EXCLUDED = {"KRW-BTT", "KRW-THETA", "KRW-SNT", "KRW-USDT", "KRW-USDC",
            "KRW-RLUSD", "KRW-DAI", "KRW-USDS"}
FEE = .0005
DAY = 86400


def minute(rows):
    quotes = [(x["bid"], x["ask"]) for x in rows if x.get("bid") and x.get("ask")]
    if len(quotes) < 4 or not rows[-1].get("ask") or not rows[-1].get("bid"):
        return None
    traded = [x for x in rows if x.get("n", 0) and x.get("l") and x.get("h")]
    if not traded:
        return None
    bid, ask = quotes[-1]
    return dict(bid=bid, ask=ask, mid=(bid+ask)/2,
                low=min(x["l"] for x in traded), high=max(x["h"] for x in traded),
                sell=sum(x["sell_krw"] for x in traded),
                cash=sum(x["sell_krw"]+x["buy_krw"] for x in traded))


def defense(a, bounce, b):
    # Two one-minute sell waves with a rebound between them.
    first = (a["high"]-a["low"])/a["high"]
    second = (bounce["mid"]-b["low"])/bounce["mid"]
    return (a["sell"] >= 100000 and a["sell"] >= .55*a["cash"]
            and b["sell"] >= .55*b["cash"] and .8 <= b["sell"]/a["sell"] <= 1.25
            and first >= .005 and a["mid"] <= a["low"]*1.003
            and bounce["mid"] >= a["mid"]*1.005 and b["low"] > a["low"]
            and 0 < second <= first*.65)


class Study:
    def __init__(self, db):
        self.db = db
        self.history = defaultdict(lambda: deque(maxlen=19))
        self.last = {}
        self.pending = []

    def advance(self, t, bars):
        active = []
        for trial in self.pending:
            age = t-trial["at"]
            b = bars.get(trial["market"])
            if trial["last"] < trial["at"]+900 and t-trial["last"] > 90:
                trial["gap"] = True
            if age <= 900 and age > 0:
                prev = trial["prev"]
                if b and age <= 90 and trial["immediate"] is None:
                    trial["immediate"] = b["ask"]
                if b and b["ask"] <= trial["limit"]:
                    trial["near_low"] = trial["limit"]
                if b and prev and trial["dipped"] and b["mid"] > prev and trial["rebound"] is None:
                    trial["rebound"] = b["ask"]
                if b and b["mid"] < trial["initial"]:
                    trial["dipped"] = True
                if not b or t-trial["last"] > 90:
                    trial["gap"] = True
                trial["prev"] = b["mid"] if b else None
            trial["last"] = t
            if age < DAY:
                active.append(trial)
                continue
            for method in ("immediate", "near_low", "rebound"):
                gain = None
                price = trial[method]
                if (not b or age > DAY+90 or trial["gap"] or price is None and method == "immediate"):
                    outcome = "missing"
                elif price is None:
                    outcome = "unfilled"
                else:
                    gain = b["bid"]*(1-FEE)/(price*(1+FEE))-1
                    outcome = "filled"
                self.db.execute("INSERT OR IGNORE INTO entries VALUES (?,?,?,?,?,?)",
                    (trial["at"],trial["market"],trial["setup"],method,outcome,gain))
        self.pending = active

    def step(self, t, bars):
        self.advance(t, bars)
        windows = {}
        for m,b in bars.items():
            hist = self.history[m]
            if hist and t-hist[-1][0] > 90:
                hist.clear()
            hist.append((t,b))
            h = [x for _,x in hist]
            if len(h) >= 3:
                setup = ("sell_defense" if defense(*h[-3:]) else
                         "turnover_only" if b["cash"] >= 1.5*h[-2]["cash"] else None)
                if setup and t-self.last.get((m,setup), -DAY) >= 3600:
                    self.last[m,setup] = t
                    self.pending.append(dict(at=t,market=m,setup=setup,initial=b["mid"],
                        limit=min(x["low"] for x in h[-3:]),prev=b["mid"],last=t,gap=False,
                        dipped=False,immediate=None,near_low=None,rebound=None))
            if len(h) == 19:
                windows[m] = h
        # First 3% crossing from the five-minute starting mid. Compare to
        # non-crossers on exactly the same clock, matched on pre-event turnover.
        winners, controls = [], []
        for m,h in windows.items():
            target = h[-6]["mid"]*1.03
            if max(x["high"] for x in h[-5:-1]) >= target:
                continue
            (winners if h[-1]["high"] >= target else controls).append(m)
        for lag in (5,15):
            pool = set(controls)
            for m in sorted(winners):
                i = 18-lag
                a = windows[m][i]
                peers = [p for p in pool if a["cash"] > 0 and
                         .8 <= windows[p][i]["cash"]/a["cash"] <= 1.25]
                if not peers:
                    self.db.execute("INSERT OR IGNORE INTO pairs VALUES (?,?,?,?,?,?,?,?)",
                                    (t,m,lag,None,None,None,None,None))
                    continue
                p = min(peers,key=lambda p:(abs(math.log(windows[p][i]["cash"]/a["cash"])),p))
                pool.remove(p)
                values = []
                for name,market in (("case",m),("control",p)):
                    h = windows[market]
                    values.extend((int(defense(*h[i-2:i+1])),
                                   h[i]["cash"]/median(x["cash"] for x in h[i-3:i])))
                self.db.execute("INSERT OR IGNORE INTO pairs VALUES (?,?,?,?,?,?,?,?)",
                                (t,m,lag,p,*values))


class StopComparison:
    """Replay actual monitored entries against the same sequence of observed bids."""
    def __init__(self, root, now, db):
        self.db = db
        self.now = now
        self.active = defaultdict(list)
        self.lows = defaultdict(deque)
        self.previous = {}
        self.seen_until = None
        self.session = None
        self.waiting = deque()
        self.status = "tracking_database_unavailable"
        db.execute("""CREATE TABLE IF NOT EXISTS stop_comparison_v1(
            signal TEXT PRIMARY KEY, source TEXT, started REAL, status TEXT,
            touch REAL, close_1m REAL, prior_low REAL)""")
        path = root/"pc-signal-tracking-v1.sqlite3"
        if not path.exists():
            return
        import contextlib
        with contextlib.closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as src:
            src.row_factory = sqlite3.Row
            if not src.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='signals'").fetchone():
                return
            done = {r[0] for r in db.execute("SELECT signal FROM stop_comparison_v1 WHERE started>=?", (now-3*DAY,))}
            for r in src.execute("""SELECT id,market,started,entry,t1,stop FROM signals
                        WHERE started BETWEEN ? AND ? ORDER BY started""",(now-3*DAY,now-DAY)):
                if r["id"] not in done and r["market"] not in EXCLUDED and 0 < r["stop"] < r["entry"] < r["t1"]:
                    self.waiting.append(dict(r))
        self.status = "ok"

    def finish(self, r, status):
        returns = [None]*3
        if status == "observed":
            returns = [p*(1-FEE)/(r["entry"]*(1+FEE))-1 for p in r["exits"]]
        self.db.execute("INSERT OR IGNORE INTO stop_comparison_v1 VALUES(?,?,?,?,?,?,?)",
                        (r["id"], "V20" if r["id"].startswith("V20:") else "PC",
                         r["started"],status,*returns))

    def batch(self, row):
        start, end = row["start"], row["end"]
        continuous = (self.seen_until is not None and abs(start-self.seen_until)<=1
                      and self.session == row["session"])
        valid = row["complete"] and 9 <= end-start <= 15
        if not continuous or not valid:
            for trials in self.active.values():
                for r in trials:
                    self.finish(r,"data_gap")
            self.active.clear()
            self.lows.clear()
            self.previous.clear()
        self.seen_until = end if valid else None
        self.session = row["session"]
        if not valid:
            return
        while self.waiting and self.waiting[0]["started"] < end:
            r = self.waiting.popleft()
            # Only fully pre-entry snapshots identify the prior three-minute low.
            hist = [(a,b,lo) for a,b,lo in self.lows[r["market"]]
                    if b <= r["started"] and a >= r["started"]-195]
            prices = [lo for _,_,lo in hist if lo is not None]
            if (not prices or hist[0][0] > r["started"]-170 or
                    hist[-1][1] < r["started"]-15 or min(prices)>=r["entry"]):
                self.finish(r,"no_pre_entry_low")
                continue
            r.update(low=min(prices),exits=[None]*3)
            self.active[r["market"]].append(r)
        for m in list(self.active):
            x = row["rows"].get(m,{})
            bid = x.get("bid")
            remaining = []
            for r in self.active[m]:
                # Raw summary has no timestamps for individual book updates in
                # a partial entry bucket. Begin with a fully post-entry bucket.
                if start < r["started"]:
                    remaining.append(r)
                    continue
                if not bid or not x.get("book_n") or end > r["started"]+DAY+15:
                    self.finish(r,"data_gap")
                    continue
                exits = r["exits"]
                deadline = end >= r["started"]+DAY
                if bid >= r["t1"] or deadline:
                    for i,p in enumerate(exits):
                        if p is None:
                            exits[i] = bid
                else:
                    if exits[0] is None and bid <= r["stop"]:
                        exits[0] = bid
                    if exits[2] is None and bid < r["low"]:
                        exits[2] = bid
                    boundary = int(end//60)*60
                    if exits[1] is None and start < boundary <= end and boundary > r["started"]:
                        # A 10s bucket can straddle a wall-clock minute. Only
                        # decide when all possible closing trades agree.
                        prev_at, prev = self.previous.get(m, (0,None))
                        if prev_at <= boundary-60 and not x.get("n"):
                            remaining.append(r)
                            continue
                        if end == boundary:
                            prices = [x.get("c") or prev]
                        else:
                            prices = [prev]
                            if x.get("n"):
                                prices.extend([x.get("l"),x.get("h")])
                        if None in prices or min(prices) < r["stop"] <= max(prices):
                            self.finish(r,"uncertain_minute_close")
                            continue
                        if max(prices) < r["stop"]:
                            exits[1] = bid
                if all(p is not None for p in exits):
                    self.finish(r,"observed")
                else:
                    remaining.append(r)
            if remaining:
                self.active[m] = remaining
            else:
                del self.active[m]
        for m,x in row["rows"].items():
            hist = self.lows[m]
            while hist and hist[0][1] < end-200:
                hist.popleft()
            if hist and start-hist[-1][1] > 1:
                hist.clear()
            hist.append((start,end,x.get("l")))
            if x.get("c"):
                self.previous[m] = (end,x["c"])

    def report(self):
        counts = dict(self.db.execute("SELECT status,count(*) FROM stop_comparison_v1 GROUP BY status"))
        rows = []
        for method in ("touch","close_1m","prior_low"):
            # Mean of the worst ceil(10% of all paired returns), including fees.
            values = [r[0] for r in self.db.execute(
                f"SELECT {method} FROM stop_comparison_v1 WHERE status='observed' ORDER BY {method}")]
            n = len(values)
            tail = max(1,math.ceil(n*.1))
            rows.append(dict(method=method,n=n,mean_net=sum(values)/n if n else None,
                             worst_decile_mean=sum(values[:tail])/tail if n else None))
        return dict(status=self.status,counts=counts,methods=rows,
                    awaiting_price_history=len(self.waiting)+sum(map(len,self.active.values())),
                    target="original_t1",horizon_hours=24,prior_low_minutes=3,
                    quote_resolution="observed 10s end bids; shared complete cases")


def replay(root, now, db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS entries(at REAL,market TEXT,setup TEXT,method TEXT,
            outcome TEXT,net REAL,PRIMARY KEY(at,market,setup,method));
        CREATE TABLE IF NOT EXISTS pairs(at REAL,market TEXT,lag INTEGER,peer TEXT,
            case_defense INTEGER,case_volume REAL,control_defense INTEGER,control_volume REAL,
            PRIMARY KEY(at,market,lag));
    """)
    stops = StopComparison(root, now, db)
    study = Study(db)
    group = []
    for path in sorted((root/"live").glob("summary-*.jsonl.gz")):
        if path.stat().st_mtime < now-3*DAY:
            continue
        group.clear()
        try:
            with gzip.open(path,"rt",encoding="utf-8") as src:
                for line in src:
                    row = json.loads(line)
                    stops.batch(row)
                    # Keep grouping anchored to each file so replays use identical signals.
                    if not row["complete"] or not 9 <= row["end"]-row["start"] <= 15:
                        group.clear()
                        continue
                    if group and (row["session"] != group[-1]["session"] or
                                  abs(row["start"]-group[-1]["end"]) > 1):
                        group.clear()
                    group.append(row)
                    if len(group) < 6:
                        continue
                    buckets = defaultdict(list)
                    for batch in group:
                        for m,x in batch["rows"].items():
                            if m not in EXCLUDED:
                                buckets[m].append(x)
                    bars = {m:b for m,rows in buckets.items()
                            if len(rows)==6 and (b:=minute(rows)) is not None}
                    study.step(group[-1]["end"], bars)
                    group.clear()
        except EOFError:
            # The collector may still be appending the final gzip member.
            continue
    db.commit()
    db.row_factory = sqlite3.Row
    closed = [dict(r) for r in db.execute("""
        SELECT setup,method,count(*) signals,sum(outcome='filled') filled,
        sum(outcome='missing') missing,sum(outcome='unfilled') unfilled,
        avg(net) mean_net_filled,
        avg(CASE WHEN outcome='unfilled' THEN 0 ELSE net END) mean_net_per_observed_signal
        FROM entries GROUP BY setup,method""")]
    pairs = [dict(r) for r in db.execute("""
        SELECT lag,count(*) cases,count(peer) matched,avg(case_defense) case_defense_rate,
        avg(control_defense) control_defense_rate,avg(case_volume) case_turnover_multiple,
        avg(control_volume) control_turnover_multiple FROM pairs GROUP BY lag""")]
    return dict(as_of=now, stop_comparison=stops.report(), closed=closed, pre_surge=pairs,
                pending=len(study.pending), fee_per_side=FEE, horizon_hours=24,
                entry_window_minutes=15, replay_days=3)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--loop",action="store_true")
    args = parser.parse_args()
    ROOT.mkdir(parents=True,exist_ok=True)
    if args.loop and os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
        kernel.CreateMutexW.restype = ctypes.c_void_p
        handle = kernel.CreateMutexW(None, False, "Local\\UpbitEntryStudy")
        if not handle or ctypes.get_last_error() == 183:
            return
    while True:
        with sqlite3.connect(ROOT/"entry-study.sqlite3") as db:
            report = replay(ROOT,time.time(),db)
        target = ROOT/"entry-study.json"
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(report,indent=2,allow_nan=False),encoding="utf-8")
        tmp.replace(target)
        if not args.loop:
            break
        time.sleep(6*3600)


if __name__ == "__main__":
    main()
