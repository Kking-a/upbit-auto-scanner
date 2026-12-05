"""Read local PC research events and send research-only alerts.
No orders, no bot polling, no credential output, no GitHub writes."""
import argparse
import json
import math
import os
import time
import zlib
from datetime import datetime, timezone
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

def select(records,now):
    selected=[]
    for r in records:
        if r.get("kind")!="observation" or not 0<=now-r.get("at",0)<=90:
            continue
        labels=[x for x in r.get("labels",[]) if x in LABELS]
        if not labels:
            continue
        q=r.get("quote",{})
        spread=q.get("spread")
        if not isinstance(spread,(int,float)) or not math.isfinite(spread) or not 0<=spread<=.012:
            continue
        shock=any(x in labels for x in ("up3_short_window","down3_short_window"))
        if not shock:
            # For experimental early alerts, require two corroborating indicators.
            if len(labels)<2 or spread>.008:
                continue
        selected.append((shock,r,labels))
    return sorted(selected,key=lambda x:(x[0],abs(x[1].get("move",0))),reverse=True)

def message(selected,names=None):
    names=names or {}
    lines=["[PC 실시간 연구 신호] 실제 주문 없음"]
    for _,r,labels in selected[:5]:
        q=r["quote"]
        line=coin_label(r["m"],names)+" | "+"/".join(LABELS[x] for x in labels)
        line+="\n관측 매도호가 "+format(q["ask"],".10g")+"원"
        line+=" / 단기 변화 "+format(r["move"],"+.2%")
        if r.get("recent_buy") is not None:
            line+=" / 매수체결 "+format(r["recent_buy"],".1%")
        lines.append(line)
    if len(selected)>5:
        lines.append("그 외 "+str(len(selected)-5)+"건은 PC 기록에 보관")
    lines.append("연구용 추정 신호 · 매수 추천 아님")
    return "\n\n".join(lines)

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
    if not send(token,chat,"PC 연구 수집 정상 | 미검증 연구 신호는 기록만 저장 | 실제 주문 없음"):
        raise SystemExit("Telegram startup test failed")
    started=time.time()
    health=ROOT.parent/"notifier-health.txt"
    health_ok=True
    health_written=0
    names=load_names()
    names_checked=time.monotonic()
    offsets={}
    last={}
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
        hits=[]
        for shock,r,labels in select(records,now):
            m=r["m"]
            group="shock" if shock else "early"
            if now-last.get((m,group),0)>=300:
                hits.append((shock,r,labels))
                last[(m,group)]=now
        if hits:
            # Raw experimental observations remain in the collector files. No push
            # until a separately validated target/stop model is available.
            print("Research signals recorded without push:",len(hits),flush=True)
        last={k:v for k,v in last.items() if now-v<3600}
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
         "labels":["buy_flow_reversal","early_volume_turn"],"quote":{"ask":100,"spread":.002},
         "move":.01,"recent_buy":.65}]}
    payload=gzip.compress((json.dumps(row)+"\n").encode())
    with tempfile.TemporaryDirectory() as d:
        p=Path(d)/"test.gz"
        p.write_bytes(payload+payload[:8])
        rows,pos=read_members(p,0)
        assert len(rows)==1 and pos==len(payload)
        with p.open("ab") as f: f.write(payload[8:])
        rows,pos=read_members(p,pos)
        assert len(rows)==1 and pos==2*len(payload)
    hits=select(row["records"],101)
    assert len(hits)==1 and "TEST" in message(hits)
    assert "테스트코인(TEST)" in message(hits,{"KRW-TEST":"테스트코인"})
    assert coin_label("KRW-UNKNOWN",{})=="UNKNOWN"
    assert not select(row["records"],200)
    print("Notifier self-test OK")

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--self-test",action="store_true")
    args=parser.parse_args()
    try:
        selftest() if args.self_test else run()
    except KeyboardInterrupt:
        print("Notifier stopped.")
