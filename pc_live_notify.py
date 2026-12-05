"""Read local PC research events and send research-only alerts.
No orders, no bot polling, no credential output, no GitHub writes."""
import argparse
import json
import math
import os
import time
import zlib
from datetime import datetime, timezone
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

def select(records,now):
    """Research-only early observations, never raw shock or sell signals."""
    selected=[]
    for r in records:
        try:
            m=r["m"]; at=r["at"]; q=r["quote"]
            if r["kind"]!="observation" or m in EXCLUDED or not 0<=now-at<=MAX_AGE:
                continue
            labels=set(r.get("labels",[]))
            if labels & {"down3_short_window","sell_pressure_resilience_proxy"}: continue
            episodes=set(r.get("entry_episodes",[])) & {"early_entry_ready","breakout_continuation"}
            breakout="breakout_continuation" in episodes
            if not labels & EARLY_LABELS and not episodes: continue
            ask,bid,spread=q["ask"],q["bid"],q["spread"]
            buy,old,ratio,move,low=(r.get(k) for k in ("recent_buy","previous_buy","cash_ratio","move","low_proxy"))
            if not all(finite(x) for x in (ask,bid,spread,buy,move,low)): continue
            if not (0<low<=ask and 0<bid<=ask and 0<=spread<=.004 and .55<=buy<=1 and -.003<=move<=.025): continue
            if not breakout and (ask/low>1.025 or move>.02 or "up3_short_window" in labels): continue
            if not 0<=now-q["at"]<=MAX_AGE: continue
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
            score=buy+(.2 if reversal else 0)+(.2 if volume else 0)
            ceiling=min(ask*1.005,(r["recent_support"]*.995*.9995/(1.0005*.975)) if breakout else low*1.025)
            if ceiling<ask: continue
            selected.append(dict(m=m,at=at,ask=ask,ceiling=ceiling,buy=buy,move=move,
                stage=stage,score=score,labels=[x for x in sorted(labels) if x in EARLY_LABELS],
                levels=paper_levels(ask,bid,ceiling,r["recent_support"] if breakout else low),
                episode=r.get("id") if episodes and stage==2 else None,breakout=breakout))
        except (KeyError,TypeError,ValueError,ArithmeticError): continue
    return sorted(selected,key=lambda x:(x["stage"],x["score"],x["at"]),reverse=True)

def eligible(selected,history,now):
    recent=[x for x in history if 0<=now-x["at"]<=COOLDOWN]
    latest={}
    for x in recent: latest[x["m"]]=x
    remaining=max(0,HOURLY_CAP-sum(now-x["at"]<3600 for x in recent))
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
        if remaining<=0 and not fresh_episode: continue
        item=dict(a,upgrade=upgrade or bool(prev and fresh_episode))
        if not fresh_episode: remaining-=1
        result.append(item)
        latest[a["m"]]=item
    return result

def message(selected,names=None):
    names=names or {}
    lines=["[PC 실시간 관심 후보] 검증 부족"]
    for a in selected:
        title=("급등 후 추가 상승 조건 (모의 후보)" if a.get("breakout") else
               "새로운 진입 조건 재포착 (모의 후보)" if a["upgrade"] else
               "강한 진입 조건 (모의 후보)" if a["stage"]==2 else "초기 매집 추정")
        lev=a.get("levels")
        status="모의 진입 조건 충족" if lev and a["stage"]==2 else "대기"
        def price(p): return f"{p:,.8f}".rstrip("0").rstrip(".")
        block=coin_label(a["m"],names)+" | "+title+"\n상태: "+status
        if lev:
            p=lev["entry"]; hi=lev["upper"]
            label="추천 매수가 (모의)" if a["stage"]==2 else "관찰 가격대 (모의)"
            zone=price(p)+"~"+price(hi) if hi>p else price(p)
            block+="\n"+label+": "+zone+"원"
            for key,label in (("t1","1차 목표가"),("t2","2차 목표가"),("stop","손절가")):
                block+="\n"+label+": "+price(lev[key])+"원 ("+format(net(p,lev[key]),"+.2%")+")"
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

def run():
    token=(keyring.get_password(SERVICE,"telegram_bot_token") or "").strip()
    chat=(keyring.get_password(SERVICE,"telegram_chat_id") or "").strip()
    if not token or not chat:
        raise SystemExit("Telegram credentials missing")
    if not send(token,chat,"PC 실시간 관심 후보 알림 시작 | 미검증 신호 선별 | 실제 주문 없음"):
        raise SystemExit("Telegram startup test failed")
    started=time.time()
    health=ROOT.parent/"notifier-health.txt"
    health_ok=True
    health_written=0
    names=load_names()
    names_checked=time.monotonic()
    offsets={}
    history=load_alert_history()
    pending=[]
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
        history=[x for x in history if 0<=now-x["at"]<=COOLDOWN]
        pending=[x for x in pending if 0<=now-x["at"]<=MAX_AGE]+select(records,now)
        pending.sort(key=lambda x:(x["stage"],x["score"],x["at"]),reverse=True)
        hits=eligible(pending,history,now)
        if hits:
            health_ok=send(token,chat,message(hits,names))
            if health_ok:
                history.extend(dict(m=x["m"],at=time.time(),stage=x["stage"],ceiling=x["ceiling"],episode=x.get("episode")) for x in hits)
                save_alert_history(history)
                sent={x["m"] for x in hits}
                pending=[x for x in pending if x["m"] not in sent]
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
    assert "대기" in message([dict(hits[0],levels=None)])
    print("Notifier self-test OK")

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--self-test",action="store_true")
    args=parser.parse_args()
    try:
        selftest() if args.self_test else run()
    except KeyboardInterrupt:
        print("Notifier stopped.")
