"""Read local PC research events and send research-only alerts.
No orders, no bot polling, no credential output, no GitHub writes."""
import argparse
import json
import math
import os
import time
import zlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path

import keyring
import requests

ROOT=Path(os.environ.get("LOCALAPPDATA",str(Path.home()))) / "UpbitResearch" / "live"
SERVICE="UpbitResearch"
LABELS={
    "buy_flow_reversal":"매수세 반전",
    "early_volume_turn":"초기 거래대금 증가",
    "sell_pressure_resilience_proxy":"매도 압력 대비 가격 방어",
    "up3_short_window":"단기 급등",
    "down3_short_window":"단기 급락",
}
CHUNK=8*1024*1024
MARKET_ONLY={"KRW-USDT","KRW-USDC","KRW-RLUSD","KRW-DAI","KRW-USDS"}
EXCLUDED={"KRW-BTT","KRW-THETA","KRW-SNT"} | MARKET_ONLY
EARLY_LABELS={"buy_flow_reversal","early_volume_turn"}
MAX_AGE=30
COOLDOWN=6*3600
HOURLY_CAP=4
ALERT_STATE=ROOT.parent/"pc-interest-alerts-v1.json"

def finite(x):
    return isinstance(x,(int,float)) and math.isfinite(x)

MARKET_URL="https://api.upbit.com/v1/market/all"

def load_names():
    try:
        response=requests.get(MARKET_URL,timeout=10)
        response.raise_for_status()
        return {x["market"]:x["korean_name"] for x in response.json()
                if x["market"].startswith("KRW-") and x.get("korean_name")}
    except Exception:
        print("Market names unavailable; using saved names or symbols.",flush=True)
        return {}

def coin_label(m,names):
    symbol=m.removeprefix("KRW-")
    name=names.get(m)
    return f"{name}({symbol})" if name and name!=symbol else symbol

def read_members(path,offset):
    """Read only complete gzip members; leave any concurrent partial write for next poll."""
    with path.open("rb") as f:
        f.seek(offset)
        data=f.read(CHUNK)
    rows=[]
    while data:
        decoder=zlib.decompressobj(16+zlib.MAX_WBITS)
        try:
            plain=decoder.decompress(data)
        except zlib.error:
            # A damaged member (e.g. power loss) must not permanently block the tail.
            next_header=data.find(b"\x1f\x8b\x08",1)
            if next_header<0:
                offset+=max(0,len(data)-2)
                break
            offset+=next_header
            data=data[next_header:]
            continue
        if not decoder.eof:
            break
        remaining=decoder.unused_data
        offset+=len(data)-len(remaining)
        data=remaining
        try:
            rows.extend(json.loads(line) for line in plain.splitlines() if line.strip())
        except (ValueError,UnicodeError):
            continue
    return rows,offset

FEE=.0005

def tick_round(price,up):
    p=Decimal(str(price))
    units=[('1000000','1000'),('500000','500'),('100000','100'),('50000','50'),('10000','10'),('5000','5'),('100','1'),('10','0.1'),('1','0.01'),('0.1','0.001'),('0.01','0.0001'),('0.001','0.00001'),('0.0001','0.000001'),('0.00001','0.0000001'),('0','0.00000001')]
    for floor,unit in units:
        if p>=Decimal(floor):
            u=Decimal(unit)
            return float((p/u).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)*u)
    raise ValueError("negative price")

def net(entry,exit_price):
    return exit_price*(1-FEE)/(entry*(1+FEE))-1

def paper_levels(ask,bid,ceiling,support):
    """Hypothetical V20-style levels using local support, not predicted prices."""
    if not all(finite(x) and x>0 for x in (ask,bid,ceiling,support)):
        return None
    stop=tick_round(support*.995,False)
    if not 0<stop<bid<=ask<=ceiling:
        return None
    k=(1-FEE)/(1+FEE)
    t1=tick_round(ask/k*1.03,True)
    t2=tick_round(ask/k*1.05,True)
    risk=-net(ask,stop)
    if not 0<risk<=.025 or net(ask,t2)/risk<2:
        return None
    hi=tick_round(min(ceiling,k*stop/.975,k*(t2+2*stop)/3),False)
    if hi<ask or not 0<-net(hi,stop)<=.025 or net(hi,t2)/-net(hi,stop)<2:
        return None
    return dict(entry=ask,upper=hi,stop=stop,t1=t1,t2=t2)

def volume_pattern(record):
    # The producer writes recent samples before older samples.
    points = sorted((x["at"], x["mid"]) for x in record.get("context", [])
                    if isinstance(x, dict) and finite(x.get("at"))
                    and finite(x.get("mid")) and x["mid"] > 0)
    if (len(points) < 5 or points[-1][0] != record["at"]
            or any(not 0 < b[0]-a[0] <= 20 for a,b in zip(points, points[1:]))):
        return "unclear"
    prices = [p for _, p in points]
    low = prices[0]
    peak = low
    faded = False
    for price in prices[1:]:
        if price < low:
            low = peak = price
            continue
        peak = max(peak, price)
        if peak >= low * 1.03 and price <= peak * .99:
            faded = True
    if faded and prices[-1] <= max(prices) * .99:
        return "fade"
    # Require a low, bounce, pullback above that low, and recovery in order.
    bottom = min(prices)
    after_low = prices[prices.index(bottom)+1:-1]
    if after_low and prices[-1] <= bottom * 1.025:
        peak = max(after_low)
        pullback = after_low[after_low.index(peak)+1:]
        if (pullback and peak >= bottom * 1.005 and bottom <= min(pullback) <= peak * .997
                and prices[-1] > min(pullback) and prices[-1] > prices[-2]):
            return "retest"
    return "sideways" if max(prices)/bottom <= 1.005 else "unclear"

def select(records,now):
    """Research-only early observations, never raw shock or sell signals."""
    selected=[]
    for r in records:
        try:
            m=r["m"]; at=r["at"]; q=r["quote"]
            if r["kind"]!="observation" or m in EXCLUDED or not 0<=now-at<=MAX_AGE:
                continue
            labels=set(r.get("labels",[]))
            if not 0<=now-q["at"]<=MAX_AGE: continue
            ratio = r.get("cash_ratio")
            pattern = volume_pattern(r) if finite(ratio) and ratio >= 1.5 else None
            if pattern == "fade":
                ask = q["ask"]
                if finite(ask) and ask > 0:
                    selected.append(dict(m=m,at=at,ask=ask,ceiling=ask,stage=1,score=0,
                                         pattern=pattern,levels=None,episode=None))
                continue
            if labels & {"down3_short_window","sell_pressure_resilience_proxy"}: continue
            episodes=set(r.get("entry_episodes",[])) & {"early_entry_ready","breakout_continuation"}
            breakout="breakout_continuation" in episodes
            if not labels & EARLY_LABELS and not episodes: continue
            ask,bid,spread=q["ask"],q["bid"],q["spread"]
            buy,old,ratio,move,low=(r.get(k) for k in ("recent_buy","previous_buy","cash_ratio","move","low_proxy"))
            if not all(finite(x) for x in (ask,bid,spread,buy,move,low)): continue
            if not (0<low<=ask and 0<bid<=ask and 0<=spread<=.004 and .55<=buy<=1 and -.003<=move<=.025): continue
            if not breakout and (ask/low>1.025 or move>.02 or "up3_short_window" in labels): continue
            reversal=finite(old) and 0<=old<=1 and buy-old>=.15
            volume=finite(ratio) and ratio>=1.5
            if not (reversal or volume): continue
            # Stronger is corroboration only, not a validated buy signal.
            stage=2 if reversal and volume and buy>=.65 and spread<=.003 else 1
            if breakout:
                support=r.get("recent_support"); jump=r.get("breakout_move")
                if not (finite(support) and finite(jump) and 0<support<ask and .03<=jump<=.15
                        and buy>=.70 and finite(ratio) and ratio>=2 and spread<=.003): continue
                stop=support*.995
                if not 0<1-stop*.9995/(ask*1.0005)<=.025: continue
                stage=2
            elif episodes and stage!=2: episodes=set()
            if volume and not breakout and pattern != "retest":
                stage = 1
                episodes = set()
            score=buy+(.2 if reversal else 0)+(.2 if volume else 0)
            ceiling=min(ask*1.005,(r["recent_support"]*.995*.9995/(1.0005*.975)) if breakout else low*1.025)
            if ceiling<ask: continue
            selected.append(dict(m=m,at=at,ask=ask,ceiling=ceiling,buy=buy,move=move,
                stage=stage,score=score,pattern=pattern,labels=[x for x in sorted(labels) if x in EARLY_LABELS],
                levels=paper_levels(ask,bid,ceiling,r["recent_support"] if breakout else low),
                episode=r.get("id") if episodes and stage==2 else None,breakout=breakout,
                entry_features={"buy":buy,"previous_buy":old if finite(old) else None,
                    "cash_ratio":ratio if finite(ratio) else None,"move":move,"spread":spread,
                    "low_distance":ask/low-1,"breakout":breakout}))
        except (KeyError,TypeError,ValueError,ArithmeticError): continue
    return sorted(selected,key=lambda x:(x["stage"],x["score"],x["at"]),reverse=True)

def trend_rejection(closes, highs, lows, mid):
    """Provisional alert-only gate: completed 1m candles and current midpoint."""
    if (min(len(closes),len(highs),len(lows)) < 30
            or not all(finite(x) and x > 0 for x in list(closes)+list(highs)+list(lows)+[mid])):
        return "data"
    r1,r5,r15,r30 = (mid/closes[-n]-1 for n in (1,5,15,30))
    lower = max(highs[-3:]) < max(highs[-6:-3]) and min(lows[-3:]) < min(lows[-6:-3])
    if r1 <= -.003 and (r5 <= -.005 or lower):
        return "short_down"
    if lower and r5 < 0 and mid < closes[-1]:
        return "lower_high_low"
    if r15 <= -.01 and r30 <= -.015 and r5 < 0 and r1 <= 0:
        return "multi_down"
    bottom=lows[-30]
    surged_peak=0
    for lo,hi in zip(lows[-29:],highs[-29:]):
        if hi>=bottom*1.03:
            surged_peak=max(surged_peak,hi)
        bottom=min(bottom,lo)
    if surged_peak and mid<=surged_peak*.99 and r1<=0 and r5<0:
        return "surge_fade"
    return None


def fresh_market(market, session):
    """Public data only, no order API."""
    base="https://api.upbit.com/v1/"
    r=session.get(base+"candles/minutes/1",params={"market":market,"count":40},timeout=4)
    r.raise_for_status()
    by={int(datetime.fromisoformat(x["candle_date_time_utc"]).replace(tzinfo=timezone.utc).timestamp()//60):x
        for x in r.json()}
    r=session.get(base+"orderbook",params={"markets":market},timeout=4)
    r.raise_for_status()
    book=r.json()[0]
    now=time.time()
    u=book["orderbook_units"][0]
    ask,bid=float(u["ask_price"]),float(u["bid_price"])
    if not (0<bid<=ask and 0<=now-book["timestamp"]/1000<=15):
        raise ValueError("stale or invalid book")
    end=int(now//60)
    if not all(t in by for t in (end-1,end-2,end-3,end-4,end-5,end-6,end-15,end-30)):
        raise ValueError("missing trend candles")
    rows=[]
    last=None
    gap=0
    for t in range(end-30,end):
        if t in by:
            x=by[t]
            last=float(x["trade_price"])
            rows.append((last,float(x["high_price"]),float(x["low_price"])))
            gap=0
        else:
            gap+=1
            if last is None or gap>2:
                raise ValueError("missing trend candles")
            rows.append((last,last,last))
    return ask,bid,trend_rejection(*zip(*rows),(ask+bid)/2)


def recheck_alert(item, session):
    """Fail closed for notifications only; research and trials continue."""
    try:
        if not 0<=time.time()-item["at"]<=MAX_AGE:
            return False
        ask,bid,reason=fresh_market(item["m"],session)
        lev=item["levels"]
        if reason or not lev["stop"]<bid<=ask<=min(lev["upper"],item["ceiling"]):
            return False
        if (ask-bid)/((ask+bid)/2)>.003:
            return False
        r=session.get("https://api.upbit.com/v1/trades/ticks",
                      params={"market":item["m"],"count":100},timeout=4)
        r.raise_for_status()
        now=time.time()
        trades={str(t["sequential_id"]):t for t in r.json()
                if 0<=now-t["timestamp"]/1000<=60 and t["ask_bid"] in ("BID","ASK")}
        if len(trades)<10 or now-max(t["timestamp"] for t in trades.values())/1000>15:
            return False
        cash=[(float(t["trade_price"])*float(t["trade_volume"]),t["ask_bid"]) for t in trades.values()]
        total=sum(x for x,_ in cash)
        buy=sum(x for x,side in cash if side=="BID")/total if total>0 else 0
        minimum=.70 if item.get("breakout") else .55
        if buy<minimum or buy<item.get("buy",minimum)-.15:
            return False
        r=session.get("https://api.upbit.com/v1/orderbook",params={"markets":item["m"]},timeout=4)
        r.raise_for_status()
        b=r.json()[0]; u=b["orderbook_units"][0]
        a,d=float(u["ask_price"]),float(u["bid_price"])
        return (0<=time.time()-item["at"]<=MAX_AGE and 0<=time.time()-b["timestamp"]/1000<=15
                and lev["stop"]<d<=a<=min(lev["upper"],item["ceiling"])
                and d>=bid*.997 and (a-d)/((a+d)/2)<=.003)
    except Exception:
        return False


def paper_candidate(item):
    if item.get("stage") != 2 or not item.get("levels"):
        return None
    if item.get("breakout"):
        return "breakout"
    if item.get("pattern") == "retest":
        return "retest"
    return None


def adaptive_policy(n, results, hits):
    """Provisional paper candidates only; re-evaluate on each matured cohort."""
    closed=len(results)
    if n<closed or (n>=10 and closed<.9*n):
        return "hold"
    # Extra 0.1% per side is a stress assumption, not measured execution cost.
    stressed=[(1+x)*.999/1.001-1 for x in results]
    if (closed>=10 and sum(stressed)/closed<=0) or (closed>=5 and all(x<0 for x in stressed[-5:])):
        return "hold"
    if closed>=30 and closed>=.9*n and sum(stressed)/closed>0:
        wins=sum(x>0 for x in stressed)
        p=wins/n
        k=1.96
        lower=(p+k*k/(2*n)-k*math.sqrt((p*(1-p)+k*k/(4*n))/n))/(1+k*k/n)
        if p>=.60 and lower>=.50 and hits/n>=.50:
            return "confirmed"
    return "provisional"


def persistent_policy(db, setup, now, rows):
    """Keep holds across restarts and rolling-window expiry."""
    results=[row[0] for row in rows if finite(row[0])]
    hits=sum(row[1]==1 for row in rows if finite(row[0]))
    status=adaptive_policy(len(rows),results,hits)
    with db:
        previous=db.execute("SELECT held_at FROM recommendation_holds WHERE setup=?",(setup,)).fetchone()
        if status=="hold":
            db.execute("INSERT OR IGNORE INTO recommendation_holds(setup,held_at) VALUES(?,?)",(setup,now))
            return "hold"
        if previous:
            fresh=[row for row in rows if row[2]>previous[0]]
            fresh_results=[row[0] for row in fresh if finite(row[0])]
            stressed=[(1+x)*.999/1.001-1 for x in fresh_results]
            recovery=(len(stressed)>=10 and len(stressed)>=.9*len(fresh)
                      and sum(stressed)/len(stressed)>0
                      and sum(x>0 for x in stressed)>=.60*len(fresh)
                      and not all(x<0 for x in stressed[-5:]))
            if status!="confirmed" or not recovery:
                return "hold"
            db.execute("DELETE FROM recommendation_holds WHERE setup=?",(setup,))
    return status


def screen_candidates(db, candidates, now):
    approved = []
    for item in candidates:
        setup = paper_candidate(item)
        if not setup:
            continue
        market = item["m"]
        lev = item["levels"]
        with db:
            # One independent observation per market/setup per six hours.
            db.execute("""INSERT INTO recommendation_trials
                (market,setup,at,entry,target,stop) SELECT ?,?,?,?,?,?
                WHERE NOT EXISTS (SELECT 1 FROM recommendation_trials
                WHERE market=? AND setup=? AND at>=?)""",
                (market,setup,item["at"],lev["entry"],lev["t1"],lev["stop"],
                 market,setup,item["at"]-COOLDOWN))
        rows=db.execute("""SELECT result,hit,at FROM recommendation_trials
                 WHERE setup=? AND at BETWEEN ? AND ? ORDER BY at,rowid""",
                 (setup,now-30*86400,now-86400-60)).fetchall()
        results=[row[0] for row in rows if finite(row[0])]
        hits=sum(row[1]==1 for row in rows if finite(row[0]))
        policy=persistent_policy(db,setup,now,rows)
        if policy=="hold":
            continue
        evidence=(len(results),sum(x>0 for x in results)/len(results),sum(results)/len(results)) if results else None
        approved.append(dict(item,evidence=evidence,policy=policy,cohort_n=len(rows)))
    return approved


def advance_recommendation_trials(db, market, at, bid):
    for trial in db.execute("""SELECT rowid,at,entry,target,stop,coalesce(last_seen,at) FROM recommendation_trials
            WHERE market=? AND result IS NULL AND hit IS NULL AND at<? AND at>=?""",
            (market,at,at-86400-60)).fetchall():
        key, started, entry, target, stop, seen = trial
        if at-seen > 90:
            db.execute("UPDATE recommendation_trials SET hit=0 WHERE rowid=?", (key,))
            continue
        expired = at >= started+86400
        if expired or bid >= target or bid <= stop:
            db.execute("UPDATE recommendation_trials SET result=?,hit=? WHERE rowid=?",
                       (net(entry,bid),int(not expired and bid>=target),key))
        elif at-seen >= 20:
            db.execute("UPDATE recommendation_trials SET last_seen=? WHERE rowid=?", (at,key))


def eligible(selected,history,now):
    recent=[x for x in history if 0<=now-x["at"]<=COOLDOWN]
    latest={}
    for x in recent: latest[x["m"]]=x
    remaining=max(0,HOURLY_CAP-sum(now-x["at"]<3600 for x in recent))
    provisional_left=max(0,1-sum(now-x["at"]<3600 and x.get("policy")=="provisional" for x in recent))
    result=[]
    for a in selected:
        if len(result)>=2: break
        if not 0<=now-a["at"]<=MAX_AGE: continue
        prev=latest.get(a["m"])
        upgrade=bool(prev and prev["stage"]==1 and a["stage"]==2
            and now-prev["at"]<=3600 and a["ask"]<=prev["ceiling"])
        fresh_episode=bool(a.get("episode") and (not prev or a["episode"]!=prev.get("episode"))
            and (not prev or now-prev["at"]>=60))
        if prev and not upgrade and not fresh_episode: continue
        if a.get("policy")=="provisional":
            if provisional_left<=0 or remaining<=0: continue
            provisional_left-=1
        if remaining<=0 and not fresh_episode: continue
        item=dict(a,upgrade=upgrade or bool(prev and fresh_episode))
        if not fresh_episode or a.get("policy")=="provisional": remaining-=1
        result.append(item)
        latest[a["m"]]=item
    return result

def message(selected,names=None):
    names=names or {}
    lines=["[PC 실시간 모의 후보]"]
    for a in selected:
        title=("급등 후 추가 상승 조건 (모의 후보)" if a.get("breakout") else
               "새로운 진입 조건 재포착 (모의 후보)" if a["upgrade"] else
               "강한 진입 조건 (모의 후보)" if a["stage"]==2 else "초기 매집 추정")
        pattern = a.get("pattern")
        if pattern == "fade":
            lines.append(coin_label(a["m"], names)+" | 급등 후 고점 밀림 · 추격매수 제외")
            continue
        if pattern and not a.get("breakout"):
            title = {"sideways":"횡보 중 거래대금 증가", "unclear":"거래대금 증가 · 방향 미확인",
                     "retest":"저점 반등 후 눌림 지지"}[pattern]
            if a["stage"] == 1 or not a.get("levels"):
                lines.append(coin_label(a["m"], names)+" | "+title+" · 관찰만")
                continue
            title += " · 모의 진입 후보"
        lev=a.get("levels")
        status="모의 진입 조건 충족" if lev and a["stage"]==2 else "대기"
        def price(p): return f"{p:,.8f}".rstrip("0").rstrip(".")
        provisional=a.get("policy")=="provisional"
        if provisional: status="조건부 모의 추천 · 검증 중 (실제 진입 보류)"
        block=coin_label(a["m"],names)+" | "+title+"\n상태: "+status
        if provisional: block+="\n검증 표본 부족/기준 미달 · 손실 누적 시 자동 보류"
        if a.get("evidence"):
            n, win, avg = a["evidence"]
            block += f"\n유사 모의 {n}건 · 수익 마감 {win:.0%} · 평균 순수익 {avg:+.2%}"
        if lev:
            p=lev["entry"]; hi=lev["upper"]
            label="조건부 모의 진입가" if provisional else "추천 매수가 (모의)" if a["stage"]==2 else "관찰 가격대 (모의)"
            zone=price(p)+"~"+price(hi) if hi>p else price(p)
            block+="\n"+label+": "+zone+"원"
            for key,label in (("t1","1차 목표가"),("t2","2차 목표가"),("stop","손절가")):
                block+="\n"+label+": "+price(lev[key])+"원 ("+format(net(p,lev[key]),"+.2%")+")"
            if a["stage"]==2:
                block+="\n추천 유효 1시간 · 매수 1호가 기준 추적"
            block+="\n추격 금지: "+price(hi)+"원 초과"
            block+="\n수익률 기준: "+price(p)+"원"
        else:
            block+="\n관찰가: "+price(a["ask"])+"원"
            block+="\n추천 매수가·1/2차 목표가·손절가: 산정 불가 (위험 기준 미충족)"
        lines.append(block)
    lines.append("실시간 관측 · 모의 가격 기준 · 목표 도달 확률 미검증 · 실제 매수 추천/주문 없음")
    return "\n\n".join(lines)

def load_alert_history():
    try:
        data=json.loads(ALERT_STATE.read_text(encoding="utf-8"))
        return [x for x in data if isinstance(x,dict) and all(k in x for k in ("m","at","stage","ceiling")) and finite(x["at"])]
    except (OSError,ValueError,TypeError): return []

def save_alert_history(history):
    try:
        ALERT_STATE.parent.mkdir(parents=True,exist_ok=True)
        tmp=ALERT_STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(history,separators=(",",":")),encoding="utf-8")
        os.replace(tmp,ALERT_STATE)
    except OSError:
        print("Alert history save failed",flush=True)

def send(token,chat,text):
    try:
        r=requests.post("https://api.telegram.org/bot"+token+"/sendMessage",
                        json={"chat_id":chat,"text":text},timeout=10)
        ok=r.status_code==200 and r.json().get("ok") is True
        if not ok:
            print("Telegram failed, HTTP",r.status_code,flush=True)
        return ok
    except Exception:
        print("Telegram network error (credentials hidden)",flush=True)
        return False

SIGNAL_LIFETIME = 3600
REBOUND_WINDOW = 48*3600
POST_STOP_HORIZONS = (300,900,1800,3600,14400,86400,172800)
POST_STOP_TOLERANCE = 60


def tracking_db(path):
    import sqlite3
    db = sqlite3.connect(path, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS daily_pc_report(
            day TEXT PRIMARY KEY, observations INTEGER NOT NULL DEFAULT 0,
            first_seen REAL NOT NULL, reported INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS recommendation_trials(
            market TEXT,setup TEXT,at REAL,entry REAL,target REAL,stop REAL,result REAL,hit INTEGER,last_seen REAL,
            PRIMARY KEY(market,setup,at));
        CREATE TABLE IF NOT EXISTS recommendation_holds(setup TEXT PRIMARY KEY,held_at REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS trial_cohorts ON recommendation_trials(setup,at);
        CREATE INDEX IF NOT EXISTS trial_active ON recommendation_trials(market,at) WHERE result IS NULL;
        CREATE TABLE IF NOT EXISTS signals (
            id TEXT PRIMARY KEY, market TEXT NOT NULL, started REAL NOT NULL,
            entry REAL NOT NULL, t1 REAL NOT NULL, t2 REAL NOT NULL, stop REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'active', first_hit INTEGER DEFAULT 0,
            last_at REAL DEFAULT 0, stopped_at REAL, stopped_price REAL,
            rebound_high REAL, rebound_high_at REAL, rebound_last REAL);
        CREATE INDEX IF NOT EXISTS live_signals ON signals(status,market);
        CREATE TABLE IF NOT EXISTS notices (
            signal TEXT, kind TEXT, at REAL, price REAL, sent INTEGER DEFAULT 0,
            PRIMARY KEY(signal,kind));
        CREATE TABLE IF NOT EXISTS entry_context (
            signal TEXT PRIMARY KEY, features TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS post_stop_summary (
            signal TEXT PRIMARY KEY, min_bid REAL NOT NULL, max_bid REAL NOT NULL,
            last_at REAL NOT NULL, first_rehit REAL, second_rehit REAL);
        CREATE TABLE IF NOT EXISTS post_stop_checkpoints (
            signal TEXT, horizon INTEGER, at REAL, bid REAL,
            PRIMARY KEY(signal,horizon));
    """)
    return db


def register_signals(db, hits, announced):
    with db:
        for h in hits:
            lev = h.get("levels")
            if h["stage"] != 2 or not lev:
                continue
            key = h["m"] + ":" + str(h.get("episode") or h["at"])
            db.execute("""INSERT OR IGNORE INTO signals
                (id,market,started,entry,t1,t2,stop) VALUES(?,?,?,?,?,?,?)""",
                (key,h["m"],announced,lev["entry"],lev["t1"],lev["t2"],lev["stop"]))
            if h.get("entry_features"):
                db.execute("INSERT OR IGNORE INTO entry_context VALUES(?,?)",
                           (key,json.dumps(h["entry_features"],allow_nan=False)))


def notice(db, row, kind, at, price=None):
    db.execute("INSERT OR IGNORE INTO notices(signal,kind,at,price) VALUES(?,?,?,?)",
               (row["id"],kind,at,price))


def record_post_stop(db,row,at,bid):
    # Retain only observed bids. Missing checkpoints remain NULL, never interpolated.
    key=row["id"]
    elapsed=at-row["stopped_at"]
    if not 0<=elapsed<=REBOUND_WINDOW+POST_STOP_TOLERANCE:
        return
    db.execute("""INSERT OR IGNORE INTO post_stop_summary VALUES(?,?,?,?,NULL,NULL)""",
               (key,row["stopped_price"],row["stopped_price"],row["stopped_at"]))
    if elapsed<=REBOUND_WINDOW:
        db.execute("""UPDATE post_stop_summary SET min_bid=min(min_bid,?),max_bid=max(max_bid,?),
            last_at=max(last_at,?),first_rehit=CASE WHEN ?>= ? THEN coalesce(first_rehit,?) ELSE first_rehit END,
            second_rehit=CASE WHEN ?>= ? THEN coalesce(second_rehit,?) ELSE second_rehit END WHERE signal=?""",
            (bid,bid,at,bid,row["t1"],at,bid,row["t2"],at,key))
    for h in POST_STOP_HORIZONS:
        if elapsed>=h:
            observed=elapsed-h<=POST_STOP_TOLERANCE
            db.execute("INSERT OR IGNORE INTO post_stop_checkpoints VALUES(?,?,?,?)",
                       (key,h,at if observed else None,bid if observed else None))


def advance_quote(db, market, at, bid):
    if not finite(bid) or bid <= 0 or not finite(at):
        return
    with db:
        advance_recommendation_trials(db,market,at,bid)
        rows = db.execute("""SELECT * FROM signals WHERE market=? AND
            status IN ('active','rebound') AND started<=? AND last_at<=?""",
            (market,at,at)).fetchall()
        for row in rows:
            key = row["id"]
            if row["status"] == "rebound":
                if at <= row["stopped_at"] + REBOUND_WINDOW + POST_STOP_TOLERANCE:
                    record_post_stop(db,row,at,bid)
                    db.execute("""UPDATE signals SET rebound_high_at=CASE WHEN ?>rebound_high
                        THEN ? ELSE rebound_high_at END, rebound_high=max(rebound_high,?),
                        rebound_last=?, last_at=? WHERE id=?""",(bid,at,bid,bid,at,key))
                continue
            if at >= row["started"] + SIGNAL_LIFETIME:
                continue
            if bid <= row["stop"]:
                notice(db,row,"stop",at,bid)
                db.execute("""UPDATE signals SET status='rebound',stopped_at=?,stopped_price=?,
                    rebound_high=?,rebound_high_at=?,rebound_last=?,last_at=? WHERE id=?""",
                    (at,bid,bid,at,bid,at,key))
                db.execute("INSERT OR IGNORE INTO post_stop_summary VALUES(?,?,?,?,NULL,NULL)",(key,bid,bid,at))
                continue
            if bid >= row["t1"] and not row["first_hit"]:
                notice(db,row,"t1",at,bid)
                db.execute("UPDATE signals SET first_hit=1 WHERE id=?",(key,))
            if bid >= row["t2"]:
                notice(db,row,"t2",at,bid)
                db.execute("UPDATE signals SET status='complete' WHERE id=?",(key,))
            db.execute("UPDATE signals SET last_at=? WHERE id=?",(at,key))


def expire_signals(db, now):
    with db:
        for row in db.execute("SELECT * FROM signals WHERE status='active' AND started<=?",
                              (now-SIGNAL_LIFETIME,)).fetchall():
            notice(db,row,"expired",row["started"]+SIGNAL_LIFETIME)
            db.execute("UPDATE signals SET status='expired' WHERE id=?",(row["id"],))
        for row in db.execute("SELECT id,stopped_at FROM signals WHERE status='rebound'").fetchall():
            for h in POST_STOP_HORIZONS:
                if now>row["stopped_at"]+h+POST_STOP_TOLERANCE:
                    db.execute("INSERT OR IGNORE INTO post_stop_checkpoints VALUES(?,?,NULL,NULL)",(row["id"],h))
        db.execute("UPDATE signals SET status='stopped' WHERE status='rebound' AND stopped_at<?",
                   (now-REBOUND_WINDOW-POST_STOP_TOLERANCE,))


V20_FEED = "https://raw.githubusercontent.com/Kking-a/upbit-auto-scanner/main/research/v20-tracking.json"


def import_v20(db, rows, now):
    import re
    if not isinstance(rows,list):
        raise ValueError("Invalid V20 feed")
    for r in rows:
        if not isinstance(r,dict):
            continue
        m, at, levels = r.get("m"), r.get("at"), r.get("levels")
        if not isinstance(m,str) or not re.fullmatch(r"KRW-[A-Z0-9]+",m):
            continue
        if not finite(at) or not 0 <= now-at < SIGNAL_LIFETIME:
            continue
        if not isinstance(levels,dict) or not all(finite(levels.get(k)) for k in ("stop","entry","t1","t2")):
            continue
        if not 0 < levels["stop"] < levels["entry"] < levels["t1"] < levels["t2"]:
            continue
        if not isinstance(r.get("id"),str) or not r["id"].startswith(m+":"):
            continue
        with db:
            db.execute("""INSERT OR IGNORE INTO signals
                (id,market,started,entry,t1,t2,stop) VALUES(?,?,?,?,?,?,?)""",
                ("V20:"+r["id"],m,at,levels["entry"],levels["t1"],levels["t2"],levels["stop"]))


def follow_v20(path):
    db = tracking_db(path)
    session = requests.Session()
    while True:
        try:
            response = session.get(V20_FEED,params={"poll":int(time.time()//15)},timeout=8)
            response.raise_for_status()
            import_v20(db,response.json(),time.time())
            state="OK"
        except (requests.RequestException,ValueError,OSError) as exc:
            state=type(exc).__name__
        try:
            path.with_name("v20-tracking-health.txt").write_text(state,encoding="utf-8")
        except OSError:
            pass
        time.sleep(15)


def watch_quotes(path):
    from websockets.sync.client import connect
    db = tracking_db(path)
    while True:
        try:
            markets = lambda: tuple(r[0] for r in db.execute(
                """SELECT market FROM signals WHERE status IN ('active','rebound') UNION
                   SELECT market FROM recommendation_trials WHERE result IS NULL AND hit IS NULL AND at>=?
                   ORDER BY market""",(time.time()-86400-60,)))
            expire_signals(db,time.time())
            if not markets():
                time.sleep(.5)
                continue
            with connect("wss://api.upbit.com/websocket/v1",open_timeout=8,close_timeout=1) as ws:
                subscribed = ()
                check = 0
                while True:
                    if time.monotonic() >= check:
                        expire_signals(db,time.time())
                        current = markets()
                        if not current:
                            break
                        if current != subscribed:
                            ws.send(json.dumps([{"ticket":"paper-tracker"},
                                {"type":"orderbook","codes":current}]))
                            subscribed = current
                        check = time.monotonic()+.5
                    try:
                        quote = json.loads(ws.recv(timeout=.5))
                    except TimeoutError:
                        continue
                    if "error" in quote:
                        raise ValueError("orderbook subscription rejected")
                    advance_quote(db,quote["code"],quote["timestamp"]/1000,
                                  quote["orderbook_units"][0]["bid_price"])
        except Exception as exc:
            print("Tracking feed retry:",type(exc).__name__,flush=True)
            time.sleep(2)


def watch_alert_trends(path):
    """Invalidate new entry guidance, preserving original paper outcome tracking."""
    db=tracking_db(path)
    session=requests.Session()
    previous={}
    while True:
        try:
            rows=db.execute("""SELECT s.* FROM signals s WHERE s.status='active'
                AND s.started>? AND s.first_hit=0 AND NOT EXISTS
                (SELECT 1 FROM notices n WHERE n.signal=s.id AND n.kind='invalidated')
                ORDER BY s.started DESC""",(time.time()-SIGNAL_LIFETIME,)).fetchall()
            groups={}
            for row in rows:
                groups.setdefault(row["market"],[]).append(row)
            current={}
            for market,items in groups.items():
                try:
                    _,bid,reason=fresh_market(market,session)
                    if reason and reason!="data":
                        for row in items:
                            key=row["id"]
                            if key in previous and time.time()-previous[key]<=180:
                                with db:
                                    fresh=db.execute("SELECT status,first_hit FROM signals WHERE id=?",(key,)).fetchone()
                                    if fresh and fresh["status"]=="active" and not fresh["first_hit"]:
                                        notice(db,row,"invalidated",time.time(),bid)
                            else:
                                current[key]=time.time()
                except Exception:
                    pass
                time.sleep(.2)
            previous=current
        except Exception:
            previous={}
        time.sleep(60)


def deliver_notices(path,token,chat):
    db = tracking_db(path)
    labels = {"t1":"1차 목표가 도달","t2":"2차 목표가 도달","stop":"손절가 도달","expired":"추천 신호 만료","invalidated":"하락 전환 확인 · 신규 진입 추천 취소 (모의 추적 유지)"}
    while True:
        expire_signals(db,time.time())
        row = db.execute("""SELECT n.*,s.market,s.started,s.entry,s.t1,s.t2,s.stop FROM notices n
            JOIN signals s ON s.id=n.signal WHERE sent=0 ORDER BY n.at,n.rowid LIMIT 1""").fetchone()
        if row is None:
            time.sleep(.5)
            continue
        source = "V20" if row["signal"].startswith("V20:") else "PC"
        msg = f"[{source} 모의 추적] {row['market']} | {labels[row['kind']]}\n추천 시각 {datetime.fromtimestamp(row['started']):%m-%d %H:%M:%S} · 기준가 {row['entry']:g}원"
        if row["price"] is not None:
            if row["kind"]=="invalidated":
                msg += f"\n관측 매수 1호가 {row['price']:g}원 · 기존 모의 손익 추적은 계속"
            else:
                msg += f"\n설정가 {row[row['kind']]:g}원 · 관측 매수 1호가 {row['price']:g}원"
        if send(token,chat,msg):
            with db:
                db.execute("UPDATE notices SET sent=1 WHERE signal=? AND kind=?",(row["signal"],row["kind"]))
        else:
            time.sleep(10)



KST = timezone(timedelta(hours=9))


def record_observations(db, records, now):
    counts = {}
    for row in records:
        at = row.get("at")
        if row.get("kind") == "observation" and finite(at) and 0 <= at <= now:
            day = datetime.fromtimestamp(at, KST).date().isoformat()
            counts[day] = counts.get(day, 0) + 1
    today = datetime.fromtimestamp(now, KST).date().isoformat()
    counts.setdefault(today, 0)
    with db:
        for day, n in counts.items():
            if n or not db.execute("SELECT 1 FROM daily_pc_report WHERE day=?", (day,)).fetchone():
                db.execute("""INSERT INTO daily_pc_report(day,observations,first_seen)
                    VALUES(?,?,?) ON CONFLICT(day) DO UPDATE SET
                    observations=observations+excluded.observations""", (day,n,now))


def send_quiet_report(db, now, deliver):
    local = datetime.fromtimestamp(now, KST)
    if local.hour < 21:
        return
    day = local.date().isoformat()
    row = db.execute("SELECT * FROM daily_pc_report WHERE day=?", (day,)).fetchone()
    if not row or row["reported"]:
        return
    midnight = local.replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
    if db.execute("SELECT 1 FROM signals WHERE started BETWEEN ? AND ? LIMIT 1",
                  (midnight,now)).fetchone():
        return
    try:
        latest = max(p.stat().st_mtime for p in ROOT.glob("summary-*.jsonl.gz"))
        stamp = datetime.fromtimestamp(latest,KST).strftime("%m/%d %H:%M")
        status = ("수집 중" if 0 <= now-latest <= 90 else "수집 지연")
        status += " · 마지막 수집 "+stamp
    except (OSError,ValueError):
        status = "수집 기록 미확인"
    text = (f"{local:%m/%d %H:%M} 기준 · PC 관찰 {row['observations']}건 · "
            f"기록된 추천 0건 · {status}")
    if row["first_seen"]-midnight >= 300:
        text += " · 관찰 집계 시작 "+datetime.fromtimestamp(row["first_seen"],KST).strftime("%H:%M")
    if deliver(text):
        with db:
            db.execute("UPDATE daily_pc_report SET reported=1 WHERE day=?", (day,))


def run():
    import threading
    token=(keyring.get_password(SERVICE,"telegram_bot_token") or "").strip()
    chat=(keyring.get_password(SERVICE,"telegram_chat_id") or "").strip()
    if not token or not chat:
        raise SystemExit("Telegram credentials missing")
    if not send(token,chat,"PC 실시간 관심 후보 알림 시작 | 과거 모의 성과 기준 적용 | 실제 주문 없음"):
        raise SystemExit("Telegram startup test failed")
    started=time.time()
    health=ROOT.parent/"notifier-health.txt"
    health_ok=True
    next_report_check=0
    health_written=0
    db_path = ROOT.parent/"pc-signal-tracking-v1.sqlite3"
    signal_db = tracking_db(db_path)
    for target, args in ((follow_v20,(db_path,)),(watch_quotes,(db_path,)),(watch_alert_trends,(db_path,)),(deliver_notices,(db_path,token,chat))):
        threading.Thread(target=target,args=args,daemon=True).start()
    names=load_names()
    names_checked=time.monotonic()
    offsets={}
    history=load_alert_history()
    pending=[]
    alert_session=requests.Session()
    print("PC notifier running. Waiting for new research signals.",flush=True)
    while True:
        now=time.time()
        if time.monotonic()-names_checked >= 21600:
            names.update(load_names())
            names_checked=time.monotonic()
        today=datetime.now(timezone.utc).strftime("%Y%m%d")
        files=sorted(ROOT.glob("events-*.jsonl.gz"))
        # Today plus the previous day's file only if it was already being followed.
        records=[]
        for p in files:
            if p.name!="events-"+today+".jsonl.gz" and p not in offsets:
                continue
            try:
                pos=offsets.get(p,0)
                if p.stat().st_size<pos:
                    pos=0
                rows,offsets[p]=read_members(p,pos)
                for row in rows:
                    records.extend(r for r in row.get("records",[]) if r.get("at",0)>=started)
            except OSError:
                continue
        now=time.time()
        record_observations(signal_db, records, now)
        history=[x for x in history if 0<=now-x["at"]<=COOLDOWN]
        pending=[x for x in pending if 0<=now-x["at"]<=MAX_AGE]+select(records,now)
        fades = {}
        for item in pending:
            if item.get("pattern") == "fade":
                fades[item["m"]] = max(fades.get(item["m"], 0), item["at"])
        pending = [item for item in pending if item["m"] not in fades or
                   item["at"] > fades[item["m"]] or
                   (item["at"] == fades[item["m"]] and item.get("pattern") == "fade")]
        pending.sort(key=lambda x:(x["stage"],x["score"],x["at"]),reverse=True)
        hits=eligible(screen_candidates(signal_db,pending,now),history,now)
        hits=[h for h in hits if recheck_alert(h,alert_session)]
        if hits:
            health_ok=send(token,chat,message(hits,names))
            if health_ok:
                register_signals(signal_db,hits,time.time())
                history.extend(dict(m=x["m"],at=time.time(),stage=x["stage"],ceiling=x["ceiling"],episode=x.get("episode"),policy=x.get("policy")) for x in hits)
                save_alert_history(history)
                sent={x["m"] for x in hits}
                pending=[x for x in pending if x["m"] not in sent]
        if now >= next_report_check:
            send_quiet_report(signal_db,now,lambda msg:send(token,chat,msg))
            next_report_check=now+60
        # Unsent observations expire instead of being delivered late.
        pending=pending[:100]
        offsets={p:v for p,v in offsets.items() if p.exists() and
                 (p.name=="events-"+today+".jsonl.gz" or now-p.stat().st_mtime<120)}
        if time.monotonic()-health_written>=15:
            try:
                health.parent.mkdir(parents=True,exist_ok=True)
                temp=health.with_suffix(".tmp")
                temp.write_text("OK" if health_ok else "FAIL",encoding="utf-8")
                os.replace(temp,health)
                health_written=time.monotonic()
            except OSError:
                pass
        time.sleep(3)

def selftest():
    import gzip
    import tempfile
    row={"records":[{"kind":"observation","m":"KRW-TEST","at":100,
         "labels":["buy_flow_reversal","early_volume_turn"],"quote":{"ask":100,"bid":99.8,"spread":.002,"at":100},
         "context":[{"at":at,"mid":mid} for at,mid in zip((60,70,80,90,100),(99,99.6,100,99.5,99.8))],
         "move":.01,"recent_buy":.65,"previous_buy":.40,"cash_ratio":2,"low_proxy":99}]}
    payload=gzip.compress((json.dumps(row)+"\n").encode())
    with tempfile.TemporaryDirectory() as d:
        p=Path(d)/"test.gz"
        p.write_bytes(payload+payload[:8])
        rows,pos=read_members(p,0)
        assert len(rows)==1 and pos==len(payload)
        with p.open("ab") as f: f.write(payload[8:])
        rows,pos=read_members(p,pos)
        assert len(rows)==1 and pos==2*len(payload)
    hits=eligible(select(row["records"],101),[],101)
    assert len(hits)==1 and hits[0]["stage"]==2 and "TEST" in message(hits)
    assert "테스트코인(TEST)" in message(hits,{"KRW-TEST":"테스트코인"})
    assert coin_label("KRW-UNKNOWN",{})=="UNKNOWN"
    assert not select(row["records"],200)
    base=row["records"][0]
    assert not select([dict(base,m="KRW-RLUSD")],101)
    assert not select([dict(base,labels=["up3_short_window","early_volume_turn"])],101)
    assert not select([dict(base,recent_buy=.45)],101)
    assert not select([dict(base,move=.04)],101)
    assert not select([dict(base,quote=dict(base["quote"],at=60))],101)
    prior=dict(m="KRW-TEST",at=90,stage=1,ceiling=101)
    assert eligible(select([base],101),[prior],101)[0]["upgrade"]
    assert not eligible(select([base],101),[dict(prior,stage=2)],101)
    assert not eligible(select([base],101),[dict(prior,ceiling=99)],101)
    assert not eligible(select([base],101),[dict(prior,m="KRW-X"+str(i)) for i in range(4)],101)
    renewed=dict(base,id="new",entry_episodes=["early_entry_ready"])
    older=dict(prior,at=0,stage=2,episode="old")
    assert eligible(select([renewed],101),[older],101)[0]["upgrade"]
    assert not eligible(select([renewed],101),[dict(older,episode="new")],101)
    surge=dict(base,id="break",labels=["breakout_continuation"],entry_episodes=["breakout_continuation"],recent_buy=.75,cash_ratio=2.5,breakout_move=.06,recent_support=99,low_proxy=94)
    assert select([surge],101)[0]["breakout"]
    assert not select([dict(surge,recent_support=95)],101)
    lev=paper_levels(100,99.8,100.5,99.5)
    assert lev and lev["upper"]>=100 and net(100,lev["t1"])>=.03 and net(100,lev["t2"])>=.05
    assert paper_levels(100,99.8,100.5,94) is None
    sample=message([dict(hits[0],levels=lev)])
    assert all(x in sample for x in ("추천 매수가","1차 목표가","2차 목표가","손절가","추격 금지","모의 진입 조건 충족"))
    assert "관찰만" in message([dict(hits[0],levels=None)])
    for path, title in (((100,100.1,100,100,100),"횡보"),((100,102,104,103,102),"추격매수 제외")):
        record = dict(base, context=[dict(at=t,mid=p) for t,p in zip((60,70,80,90,100),path)])
        items = eligible(select([record],101),[],101)
        assert items[0]["stage"] == 1 and title in message(items) and "추천 매수가" not in message(items)
    assert "저점 반등 후 눌림 지지" in sample
    with tempfile.TemporaryDirectory() as d:
        db_path = Path(d)/"tracking.sqlite3"
        db = tracking_db(db_path)
        signal = dict(m="KRW-TEST",stage=2,at=100,levels=dict(entry=100,t1=103,t2=105,stop=98))
        register_signals(db,[signal,signal,dict(signal,stage=1,at=99)],100)
        advance_quote(db,"KRW-TEST",99,110)
        advance_quote(db,"KRW-TEST",101,106)
        advance_quote(db,"KRW-TEST",102,106)
        assert [x[0] for x in db.execute("SELECT kind FROM notices ORDER BY rowid")]==["t1","t2"]
        register_signals(db,[dict(signal,at=120)],120)
        advance_quote(db,"KRW-TEST",121,103)
        advance_quote(db,"KRW-TEST",122,97)
        db.close()
        db = tracking_db(db_path)
        advance_quote(db,"KRW-TEST",123,110)
        register_signals(db,[dict(signal,at=130)],130)
        advance_quote(db,"KRW-TEST",3730,108)
        expire_signals(db,3730)
        expire_signals(db,3731)
        assert db.execute("SELECT rebound_high FROM signals WHERE status='rebound'").fetchone()[0]==110
        advance_quote(db,"KRW-TEST",122+14400,90)
        advance_quote(db,"KRW-TEST",122+172800,107)
        expire_signals(db,122+172861)
        assert db.execute("SELECT rebound_high FROM signals WHERE status='stopped'").fetchone()[0]==110
        assert db.execute("SELECT min_bid FROM post_stop_summary").fetchone()[0]==90
        assert db.execute("SELECT bid FROM post_stop_checkpoints WHERE horizon=14400").fetchone()[0]==90
        assert db.execute("SELECT bid FROM post_stop_checkpoints WHERE horizon=172800").fetchone()[0]==107
        assert db.execute("SELECT bid FROM post_stop_checkpoints WHERE horizon=300").fetchone()[0] is None
        assert db.execute("SELECT second_rehit FROM post_stop_summary").fetchone()[0]==123
        assert [x[0] for x in db.execute("SELECT kind FROM notices ORDER BY rowid")]==["t1","t2","t1","stop","expired"]
        db.close()
    with tempfile.TemporaryDirectory() as d:
        db = tracking_db(Path(d)/"v20.sqlite3")
        rec = dict(id="KRW-TEST:123",m="KRW-TEST",at=100,levels=signal["levels"])
        import_v20(db,[rec,rec,dict(rec,id="KRW-TEST:old",at=-4000)],101)
        register_signals(db,[signal],100)
        advance_quote(db,"KRW-TEST",102,106)
        assert db.execute("SELECT count(*) FROM signals").fetchone()[0]==2
        assert db.execute("SELECT count(*) FROM notices WHERE signal LIKE 'V20:%'").fetchone()[0]==2
        db.close()
    up=[100+i*.1 for i in range(30)]
    assert trend_rejection(up,up,up,103) is None
    down=[100-i*.1 for i in range(30)]
    assert trend_rejection(down,down,down,96.5) is not None
    fade=[100]*20+[101,103,105,104,103.8,103.5,103,102.8,102.5,102]
    assert trend_rejection(fade,fade,fade,101.5) is not None
    assert trend_rejection([100],[100],[100],100)=="data"
    with tempfile.TemporaryDirectory() as d:
        path=Path(d)/"hold.sqlite3"
        db=tracking_db(path)
        assert persistent_policy(db,"retest",100,[(-.01,0,90)]*10)=="hold"
        db.close()
        db=tracking_db(path)
        assert persistent_policy(db,"retest",200,[])=="hold"
        assert persistent_policy(db,"breakout",200,[])=="provisional"
        assert persistent_policy(db,"retest",200,[(.03,1,90)]*40)=="hold"
        assert persistent_policy(db,"retest",200,[(.03,1,90)]*30+[(.03,1,110)]*9)=="hold"
        assert persistent_policy(db,"retest",200,[(.03,1,90)]*30+[(.03,1,110)]*10)=="confirmed"
        assert not db.execute("SELECT 1 FROM recommendation_holds WHERE setup='retest'").fetchone()
        db.close()
    assert adaptive_policy(0,[],0)=="provisional"
    assert adaptive_policy(10,[-.01]*10,0)=="hold"
    assert adaptive_policy(5,[-.01]*5,0)=="hold"
    assert adaptive_policy(20,[.02]*10,10)=="hold"
    assert adaptive_policy(40,[.03]*35+[-.01]*5,35)=="hold"
    assert adaptive_policy(40,[-.01]*5+[.03]*35,35)=="confirmed"
    assert adaptive_policy(10,[.001]*10,10)=="hold"
    assert "조건부 모의 추천" in message([dict(hits[0],levels=lev,policy="provisional")])
    print("Notifier and V20 signal tracking self-test OK")

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--self-test",action="store_true")
    args=parser.parse_args()
    try:
        selftest() if args.self_test else run()
    except KeyboardInterrupt:
        print("Notifier stopped.")
