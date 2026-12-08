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


def replay(root, now, db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS entries(at REAL,market TEXT,setup TEXT,method TEXT,
            outcome TEXT,net REAL,PRIMARY KEY(at,market,setup,method));
        CREATE TABLE IF NOT EXISTS pairs(at REAL,market TEXT,lag INTEGER,peer TEXT,
            case_defense INTEGER,case_volume REAL,control_defense INTEGER,control_volume REAL,
            PRIMARY KEY(at,market,lag));
    """)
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
    return dict(as_of=now, closed=closed, pre_surge=pairs,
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
