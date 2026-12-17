"""V17 research-only, public Upbit API. No exchange orders or keys."""
import os, time, json, math, random
from pathlib import Path
import requests
import numpy as np
import pandas as pd

BASE='https://api.upbit.com/v1/'
VERSION='17.0'
STATE=Path(os.getenv('V17_STATE','v17_state.json'))
from research_v1 import EXCLUDED_MARKETS, STABLE
MIN_TURNOVER=300_000_000
FEE=.0005; SLIP=.001; NOTIONAL=100_000
HORIZONS=(1,3,6,12,24,48)
SESSION=requests.Session(); LAST={}

def api(path, **params):
    group=path.split('/')[0]
    for i in range(4):
        time.sleep(max(0,.16-(time.monotonic()-LAST.get(group,0))))
        LAST[group]=time.monotonic()
        try:
            r=SESSION.get(BASE+path,params=params,timeout=(5,12))
            if r.status_code==418: raise RuntimeError('Upbit 차단: 재호출 중단')
            if r.status_code==429 or r.status_code>=500:
                time.sleep(max(1,2**i)); continue
            if r.status_code==404: raise ValueError('market unavailable')
            r.raise_for_status()
            if r.headers.get('Remaining-Req','').strip().endswith('sec=0'): time.sleep(1.05)
            return r.json()
        except requests.RequestException:
            if i==3: raise
            time.sleep(2**i)
    raise RuntimeError('API 재시도 한도')

def utcnow(): return pd.Timestamp.now(tz='UTC')
def kst(t): return pd.Timestamp(t).tz_convert('Asia/Seoul')
def fmt(p):
    # Display only; calculations retain full precision. Not exchange order ticks.
    if not p: return '0'
    digits=max(0,min(10,5-math.floor(math.log10(abs(p)))))
    result=f'{p:,.{digits}f}'
    return result.rstrip('0').rstrip('.') if digits else result
def chunks(x,n): return (x[i:i+n] for i in range(0,len(x),n))
def warning(m):
    e=m.get('market_event') or {}
    return m.get('market_warning')=='CAUTION' or e.get('warning') or any((e.get('caution') or {}).values())

def candles(m, end, days=0):
    rows=[]; to=end.isoformat(); start=end-pd.Timedelta(days=days,hours=100)
    for _ in range(math.ceil((days*24+110)/200)+2 if days else 1):
        page=api('candles/minutes/60',market=m,count=200,to=to)
        if not page: break
        rows.extend(page); new=page[-1]['candle_date_time_utc']+'Z'
        if new==to: break
        to=new
        if days and pd.Timestamp(to)<=start: break
    if not rows: raise ValueError('봉 없음')
    d=pd.DataFrame(rows).drop_duplicates('candle_date_time_utc')
    d.index=pd.to_datetime(d.candle_date_time_utc,utc=True)
    d=d.sort_index().loc[lambda x:x.index<end].asfreq('h')
    if len(d)<81: raise ValueError('봉 부족')
    return features(d)

def features(d):
    d=d.copy(); p=d.trade_price; v=d.candle_acc_trade_volume; h=d.high_price; l=d.low_price
    d['valid']=d[['opening_price','trade_price','high_price','low_price','candle_acc_trade_volume','candle_acc_trade_price']].notna().all(axis=1).rolling(80).sum().eq(80)
    g=p.diff().clip(lower=0).ewm(alpha=1/14,adjust=False).mean(); loss=(-p.diff().clip(upper=0)).ewm(alpha=1/14,adjust=False).mean()
    d['rsi']=np.where(loss==0,np.where(g==0,50,100),100-100/(1+g/loss))
    d['ma20']=p.rolling(20).mean(); d['ma60']=p.rolling(60).mean()
    d['low48']=l.rolling(48).min(); d['high48']=h.rolling(48).max(); d['res']=h.shift().rolling(24).max()
    d['pos']=(p-d.low48)/(d.high48-d.low48).replace(0,np.nan); d['bounce']=p/d.low48-1
    d['ret24']=p.pct_change(24,fill_method=None); d['ret3']=p.pct_change(3,fill_method=None)
    macd=p.ewm(span=12,adjust=False).mean()-p.ewm(span=26,adjust=False).mean(); d['hist']=macd-macd.ewm(span=9,adjust=False).mean()
    obv=(np.sign(p.diff()).fillna(0)*v).fillna(0).cumsum(); d['obv_up']=obv>obv.shift(6)
    d['vol']=v/v.shift().rolling(20).mean().replace(0,np.nan)
    d['turn24']=d.candle_acc_trade_price.rolling(24).sum()
    d['atr']=pd.concat([h-l,(h-p.shift()).abs(),(l-p.shift()).abs()],axis=1).max(axis=1).rolling(14).mean()
    d['squeeze']=((h.rolling(6).max()-l.rolling(6).min())/p)<=.045
    d['defend']=(l<=d.low48*1.015).astype(int).rolling(12).sum()>=2
    d['clv']=(p-l)/(h-l).replace(0,np.nan)
    return d

def setup(d,btc):
    p=d.trade_price; br=btc.ret24.reindex(d.index)
    checks=pd.DataFrame({'저점권':d.pos.le(.5)&d.bounce.between(.005,.06),'반등':p.gt(p.shift())&d['hist'].gt(d['hist'].shift()),'RSI회복':d.rsi.between(35,62)&d.rsi.gt(d.rsi.shift()),'OBV유입':d.obv_up,'거래량':d.vol.ge(1.2),'저점방어':d.defend,'변동축소':d['squeeze'],'상대강세':d.ret24.gt(br),'종가강세':d.clv.ge(.6)})
    checks=checks.fillna(False).astype(bool)
    base=d.valid & btc.valid.reindex(d.index).eq(True) & d.turn24.ge(MIN_TURNOVER) & d.ret24.between(-.15,.08) & d.ret3.le(.04) & br.gt(-.03) & (d.atr/p).between(.003,.027)
    gate=base & checks['저점권'] & checks['반등'] & checks['RSI회복'] & checks.sum(axis=1).ge(6)
    return checks,gate.fillna(False),base.fillna(False)

def orderbooks(markets):
    out={}
    for batch in chunks(sorted(set(markets)),30):
        if not batch: continue
        try:
            out.update({x['market']:x for x in api('orderbook',markets=','.join(batch),count=15)})
        except RuntimeError: raise
        except ValueError:
            if len(batch)>1:
                mid=len(batch)//2
                out.update(orderbooks(batch[:mid]))
                out.update(orderbooks(batch[mid:]))
            else: print('Unavailable quote',batch[0])
        except Exception as e: print('호가 조회 실패:',type(e).__name__)
    return out

def bookinfo(b):
    if not b or not -2000<=time.time()*1000-b['timestamp']<=15_000: raise ValueError('호가 오래됨/없음')
    u=b['orderbook_units']; ask=float(u[0]['ask_price']); bid=float(u[0]['bid_price'])
    if not 0<bid<ask or not math.isfinite(ask): raise ValueError('호가 이상')
    a=sum(x['ask_price']*x['ask_size'] for x in u[:5]); z=sum(x['bid_price']*x['bid_size'] for x in u[:5])
    if not all(math.isfinite(n) and n>0 for n in (a,z)): raise ValueError('호가 잔량 없음')
    return ask,bid,(ask-bid)/((ask+bid)/2),z/(z+a),a,z

def flow(m,b):
    ask,bid,spread,imb,a,z=bookinfo(b)
    rows=api('trades/ticks',market=m,count=200); now=time.time()*1000
    rows=[r for r in rows if 0<=now-r['timestamp']<=300_000 and r['ask_bid'] in ('ASK','BID')]
    rows=list({r['sequential_id']:r for r in rows}.values())
    if len(rows)<30 or now-max(r['timestamp'] for r in rows)>60_000: raise ValueError('최근 체결 표본 부족')
    vals=np.array([r['trade_price']*r['trade_volume'] for r in rows]); buys=np.array([r['ask_bid']=='BID' for r in rows]); big=vals>=np.quantile(vals,.9)
    return dict(buy=float(vals[buys].sum()/vals.sum()),large=float(vals[big&buys].sum()/vals[big].sum()),imb=imb,spread=spread,depth=min(a,z),n=len(rows),span=(max(r['timestamp'] for r in rows)-min(r['timestamp'] for r in rows))/1000,ask=ask,bid=bid)

def levels(x):
    c=float(x.trade_price); atr=float(x.atr); low=float(x.low48)
    lower=max(low,c-.5*atr); upper=min(c*1.006,low*1.06,c+.35*atr)
    return lower,upper

def exit_levels(entry,atr,low):
    risk=max(.008*entry,1.5*atr,entry-low*.998)
    # Too distant support = no entry, rather than invent a tight stop.
    if not .008<=risk/entry<=.04: return None
    return entry-risk,entry+risk,entry+2*risk

def buy_vwap(b,notional):
    rem=notional; qty=0.
    for u in b['orderbook_units']:
        p=u['ask_price']; n=min(rem,p*u['ask_size']); qty+=n/p; rem-=n
        if rem<=1e-6: return notional/qty
    raise ValueError('매수 호가 유동성 부족')

def sell_vwap(b,qty):
    rem=qty; cash=0.
    for u in b['orderbook_units']:
        q=min(rem,u['bid_size']); cash+=q*u['bid_price']; rem-=q
        if rem<=1e-10: return cash/qty
    raise ValueError('매도 호가 유동성 부족')

def net(entry,exit): return (exit*(1-SLIP)*(1-FEE)/(entry*(1+SLIP)*(1+FEE))-1)*100

def load_state():
    if not STATE.exists(): return {'version':VERSION,'open':{},'closed':[],'watch':{},'seen':{},'scans':0}
    s=json.loads(STATE.read_text())
    if s.get('version')!=VERSION: raise ValueError('기록 버전 다름: 별도 파일 사용')
    return s

def save(s):
    STATE.parent.mkdir(parents=True,exist_ok=True); tmp=STATE.with_suffix('.tmp'); tmp.write_text(json.dumps(s,ensure_ascii=False,allow_nan=False)); tmp.replace(STATE)

def stats(a):
    a=np.asarray(a,dtype=float); n=len(a)
    if not n: return '0건 | 통계 없음'
    loss=-a[a<0].sum(); pf=f'{a[a>0].sum()/loss:.2f}' if loss>0 else '손실표본 없음'
    return f'{n}건 | 승률 {(a>0).mean()*100:.1f}% | 평균 {a.mean():+.2f}% | PF {pf}'

def update_positions(s,books,now,lines):
    for m,p in list(s['open'].items()):
        age=(now-pd.Timestamp(p['time'])).total_seconds()/3600
        gap=(now-pd.Timestamp(p['last'])).total_seconds()/60
        if gap>90: p['gap']=True
        try:
            b=books[m]; bookinfo(b); px=sell_vwap(b,p['qty'])
        except Exception:
            p['gap']=True; lines.append(f'{m}: 청산 호가 미확인 (미결 유지)'); continue
        p['last']=now.isoformat()
        if px>=p['t1'] and p['first'] is None: p['first']=round(age,3)
        reason='손절' if px<=p['stop'] else '2차목표' if px>=p['t2'] else '시간청산' if age>=48 else None
        if reason:
            p.update(exit=px,exit_time=now.isoformat(),hours=age,reason=reason,net=net(p['entry'],px))
            s['closed'].append(p); del s['open'][m]; lines.append(f'{m} 모의청산 {reason} | {p["net"]:+.2f}%')

def paper_report(s):
    closed=s['closed']; good=[p for p in closed if not p['gap']]
    out=[f'모의매매 종료: {stats([p["net"] for p in closed])}',f'미결 {len(s["open"])}건 / 관측 공백 종료 {len(closed)-len(good)}건',f'공백 없는 종료: {stats([p["net"] for p in good])}']
    for hr in range(24):
        a=[p['net'] for p in closed if kst(p['time']).hour==hr]
        if a: out.append(f'KST {hr:02d}시 진입: {stats(a)}'+(' (표본 부족)' if len(a)<30 else ''))
    # Closed trades only is not a probability estimate; mature, fully observed cohort only.
    mature=[p for p in good if (utcnow()-pd.Timestamp(p['time'])).total_seconds()>=48*3600]
    for h in HORIZONS:
        n=sum(p['first'] is not None and p['first']<=h for p in mature)
        if mature: out.append(f'{h}h 내 1차 목표 관측: {n}/{len(mature)} (종료·48h 경과 표본, 확률 아님)')
    return out

def scan():
    started=time.monotonic(); now=utcnow(); end=now.floor('h'); s=load_state(); lines=[]; errors=[]
    allm=[m for m in api('market/all',is_details='true') if m['market'].startswith('KRW-')]; names={m['market']:m['korean_name'] for m in allm}; safe={m['market'] for m in allm if not warning(m) and m['market'] not in EXCLUDED_MARKETS|STABLE}
    ticks=[]
    for batch in chunks(list(names),50): ticks+=api('ticker',markets=','.join(batch))
    # Liquidity-stratified, not only largest coins. Smaller assets still need minimum turnover.
    eligible=[t for t in ticks if t['market'] in safe and t['market']!='KRW-BTC' and t['acc_trade_price_24h']>=MIN_TURNOVER and time.time()*1000-t['trade_timestamp']<=300_000]
    ranked=sorted(eligible,key=lambda t:t['acc_trade_price_24h'],reverse=True)
    selected=[]
    for band in np.array_split(np.array(ranked,dtype=object),3):
        selected+=sorted(list(band),key=lambda t:abs(t['signed_change_rate']+.015))
    # Handle existing positions even when not shortlisted.
    books=orderbooks(list(s['open'])); update_positions(s,books,utcnow(),lines); save(s)
    btc=candles('KRW-BTC',end); candidates=[]
    for t in selected:
        m=t['market']
        try:
            d=candles(m,end); checks,gate,base=setup(d,btc); x=d.iloc[-1]; ch=checks.iloc[-1]
            if d.index[-1]!=end-pd.Timedelta(hours=1) or not bool(x.valid): raise ValueError('최근 연속 봉 부족')
            candidates.append((m,x,ch,bool(gate.iloc[-1]),bool(base.iloc[-1])))
        except RuntimeError: raise
        except Exception as e: errors.append((m,str(e)[:90]))
    candidates.sort(key=lambda r:(r[3],int(r[2].sum())),reverse=True)
    top=candidates; oldwatch=s['watch']; watch={}; opened=[]; observations=[]
    for m,x,ch,gate,base in top:
        try:
            # Fetch individually near trade sampling, not an old shared snapshot.
            b=orderbooks([m]).get(m); f=flow(m,b); at=utcnow(); lo,hi=levels(x); ask=f['ask']
            flow_ok=f['buy']>=.58 and f['large']>=.55 and f['imb']>=.50 and f['spread']<=.004 and f['depth']>=NOTIONAL*3
            prev=oldwatch.get(m); age=(at-pd.Timestamp(prev['time'])).total_seconds()/60 if prev else -1
            repeat=bool(prev and prev['ok'] and 5<=age<=90 and f['buy']>=.55)
            watch[m]={'time':at.isoformat(),'ok':bool(flow_ok and gate)}
            state='상승전조 의심' if gate and flow_ok else '분배/매도압력 의심' if f['buy']<.40 and x.pos>.6 else '매집/흡수 의심' if ch['저점권'] and ch['OBV유입'] and f['buy']>.55 else '관찰'
            reasons=[]
            if not base: reasons.append('시장/유동성/변동성 필터')
            if not gate: reasons.append('차트 필수조건')
            if not flow_ok: reasons.append('수급/호가 조건')
            if not repeat: reasons.append('연속 관측 미충족')
            if not lo<=ask<=hi: reasons.append('진입범위 이탈')
            if at.floor('h')!=end: reasons.append('신호 유효기간 경과')
            if m in s['open'] or s['seen'].get(m)==end.isoformat(): reasons.append('중복')
            entry=buy_vwap(b,NOTIONAL); lev=exit_levels(entry,float(x.atr),float(x.low48))
            if not lev or not lo<=entry<=hi: reasons.append('손절폭/체결가 범위')
            # Trade sample timestamp freshness rechecked at simulated entry.
            if not -2000<=time.time()*1000-b['timestamp']<=15_000: reasons.append('호가 지연')
            if not reasons:
                stop,t1,t2=lev; p={'market':m,'time':at.isoformat(),'last':at.isoformat(),'entry':entry,'qty':NOTIONAL/entry,'stop':stop,'t1':t1,'t2':t2,'first':None,'gap':False}
                s['open'][m]=p; s['seen'][m]=end.isoformat(); opened.append(m)
            status='모의진입' if not reasons else '대기: '+', '.join(reasons)
            msg=[f'{names[m]} ({m}) | {state}',f'차트 체크 {int(ch.sum())}/9 (확률 아님)',f'매수 체결대금 {f["buy"]*100:.1f}% | 대형체결 매수 {f["large"]*100:.1f}%',f'5호가 매수잔량 비중 {f["imb"]*100:.1f}% | 스프레드 {f["spread"]*100:.2f}%',f'체결 {f["n"]}건 / 관측폭 {f["span"]:.0f}초',f'현재 매도호가 {fmt(ask)}원',f'가상 진입범위 {fmt(lo)} ~ {fmt(hi)}원',f'추격 금지 > {fmt(hi)}원 | 유효: 다음 정시 전',f'상태: {status}']
            if lev: msg.append(f'가상 기준 {fmt(entry)} / 손절 {fmt(lev[0])}\n목표1 {fmt(lev[1])} / 목표2 {fmt(lev[2])}\n목표1은 관측만, 목표2에서 전량 모의청산')
            msg.append('급등 시각/확률: 검증 부족, 산출 보류')
            observations.append((not reasons,gate and flow_ok,'\n'.join(msg)))
        except RuntimeError: raise
        except Exception as e: errors.append((m,str(e)[:90]))
    s['watch']=watch; s['scans']+=1; save(s)
    title=f'V17 연구 전용 | {kst(now):%m/%d %H:%M} KST\n원화 {len(allm)} / 1차 {len(eligible)} / 정밀 {len(candidates)}/{len(selected)}\n수급 {len(observations)}/{len(top)} | 신규 모의 {len(opened)}\n소요 {time.monotonic()-started:.1f}초 | 오류 {len(errors)}'
    print(title)
    observations.sort(key=lambda r:(r[0],r[1]),reverse=True)
    for _,_,msg in observations[:8]: print('\n'+msg)
    for line in lines+paper_report(s): print(line)
    if errors: print('오류 예시:',errors[:5])
    print('기록:',STATE,'| 실제 주문 없음. 관측 사이의 가격 변동은 미확인.')
    return title+'\n'+'\n'.join(lines+paper_report(s)[:3])+('\n\n'+'\n\n'.join(msg for yes,_,msg in observations if yes) if opened else '\n신규 모의진입 없음')+('\n\n관찰 전조 (매수 추천 아님)\n'+'\n\n'.join([msg for yes,watch_ok,msg in observations if watch_ok and not yes][:2]) if any(watch_ok and not yes for yes,watch_ok,_ in observations) else '')

def historical(days=90,ncoins=30):
    """Fixed chart-only proxy, no parameter search, no historical orderbook inference."""
    end=utcnow().floor('h'); start=end-pd.Timedelta(days=days); btc=candles('KRW-BTC',end,days)
    universe=sorted(m['market'] for m in api('market/all',is_details='true') if m['market'].startswith('KRW-') and m['market']!='KRW-BTC')
    coins=random.Random(170).sample(universe,min(ncoins,len(universe))); records=[]; errors=[]
    for i,m in enumerate(coins):
        try:
            d=candles(m,end,days); _,gate,_=setup(d,btc); o=d.opening_price.to_numpy(); c=d.trade_price.to_numpy(); hi=d.high_price.to_numpy(); lo=d.low_price.to_numpy(); last=-1
            for j in np.flatnonzero(gate.to_numpy()):
                if j<=last or j+48>=len(d) or d.index[j+1]<start: continue
                entry=o[j+1]; x=d.iloc[j]; lower,upper=levels(x)
                if not np.isfinite(entry) or not lower<=entry<=upper: continue
                lev=exit_levels(entry,float(x.atr),float(x.low48))
                if not lev: continue
                stop,t1,t2=lev; future=np.array([o[j+1:j+49],c[j+1:j+49],hi[j+1:j+49],lo[j+1:j+49]])
                if not np.isfinite(future).all(): continue
                hit=None; exit_at=None; exit_px=None; returns={}
                for h in range(1,49):
                    k=j+h
                    if exit_at is None:
                        if o[k]<=stop or lo[k]<=stop: exit_at=h; exit_px=min(o[k],stop)
                        else:
                            if hi[k]>=t1 and hit is None: hit=h
                            if hi[k]>=t2: exit_at=h; exit_px=t2
                    if h in HORIZONS: returns[h]=net(entry,exit_px if exit_at is not None else c[k])
                records.append((kst(d.index[j+1]).hour,returns,hit)); last=j+48
        except RuntimeError: raise
        except Exception as e: errors.append((m,str(e)[:80]))
        if (i+1)%5==0: print(f'과거 통계 {i+1}/{len(coins)}',flush=True)
    print('\n=== 과거 차트 대리 통계 (실시간 수급 전략 아님) ===')
    for h in HORIZONS:
        a=[r[1][h] for r in records]; hits=sum(r[2] is not None and r[2]<=h for r in records)
        print(f'{h}시간: {stats(a)}\n1차 목표 먼저 관측 {hits}/{len(a)}'+(f' ({hits/len(a)*100:.1f}%)' if a else ''))
    print('\n=== KST 진입 시간대 / 24시간, 48시간 ===')
    for hr in range(24):
        a=[r for r in records if r[0]==hr]; print(f'{hr:02d}시 {len(a)}건'+(' (표본 부족)' if len(a)<30 else ''))
        if a: print('24h '+stats([r[1][24] for r in a])+'\n48h '+stats([r[1][48] for r in a]))
    print('오류',len(errors),errors[:3]); print('현재 상장 표본/생존편향, 차트 대리 통계, 미래 예측 확률 아님. 동시 포지션 합산 수익률 아님. 동일 봉 손절 우선. 비용 편도 수수료 0.05%+슬리피지 0.1% 가정.')
    return records

def telegram(text):
    token=os.getenv('TELEGRAM_BOT_TOKEN'); chat=os.getenv('TELEGRAM_CHAT_ID')
    if not token or not chat: raise RuntimeError('텔레그램 환경변수 누락')
    for i in range(0,len(text),3500):
        try:
            r=requests.post(f'https://api.telegram.org/bot{token}/sendMessage',json={'chat_id':chat,'text':text[i:i+3500]},timeout=15)
            if not r.ok or not r.json().get('ok'): raise RuntimeError('텔레그램 전송 실패')
        except Exception: raise RuntimeError('텔레그램 전송 실패 (토큰 비공개)') from None



if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='V17 paper research scanner')
    parser.add_argument('--historical', action='store_true', help='Run chart-only historical statistics separately')
    args = parser.parse_args()
    if args.historical:
        historical(days=90, ncoins=30)
    else:
        if not os.getenv('TELEGRAM_BOT_TOKEN') or not os.getenv('TELEGRAM_CHAT_ID'):
            raise SystemExit('텔레그램 환경변수 누락: GitHub Secrets 연결 확인')
        telegram(scan())
