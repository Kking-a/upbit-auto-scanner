"""V20: periodic early signals, sampled order flow and forward returns. No real orders.
Requires existing scanner.py and v18.py. Persists inside existing v17_state.json.
"""
import os, re, time, statistics as st, math
from collections import Counter
import v18 as old
v=old.v
NAMES={}
SEND=v.telegram

def label(m):
    return f"{NAMES.get(m,{}).get('korean_name',m)}({m[4:]})" if m.startswith('KRW-') and m in NAMES else m

def telegram(text):
    text=re.sub(r'KRW-[A-Z0-9]+',lambda x: label(x.group()),str(text))
    # Split at line boundaries to stay under Telegram message limit.
    chunk=''
    for line in text.splitlines():
        if len(chunk)+len(line)>3400:
            if chunk: SEND(chunk)
            chunk=''
        while len(line)>3400: SEND(line[:3400]); line=line[3400:]
        chunk+=line+'\n'
    if chunk.strip(): SEND(chunk.strip())

def compact_report(early_text, full_text=None):
    """Keep original calculation/state, compact scheduled notifications only."""
    lines=early_text.splitlines()
    head=lines[0].replace('V20 초기 매집 탐색','V20 5% 목표 탐색 (누락봉 개선)')
    out=[head]+lines[1:4]
    blocks=[b for b in early_text.split('\n\n')[1:] if b.strip() and any(t in b.splitlines()[0] for t in ('초기 매집 의심','매집 강화 의심'))]
    # Preserve risk flags; prioritize accumulation, never call a watch an entry.
    def priority(block):
        first=block.splitlines()[0]
        return 0 if '매집 강화 의심' in first else 1 if '초기 매집 의심' in first else 2 if '상승 돌파' in first else 3 if '분배·이탈' in first else 4
    blocks.sort(key=priority)
    for block in blocks[:3]:
        a=block.splitlines()
        if len(a)<4: continue
        out+=['',a[0],a[1],a[2],a[3].split(' / 대형매수 관측')[0]+(' / '+a[3].rsplit(' / ',1)[-1] if ' / 대형매수 관측' in a[3] else '')]
        out += [l.split(' / 신호 유효')[0] for l in a if l.startswith(('실제 거래봉','추천 매수가','매도 기준','1차 목표가','2차 목표가','손절가','손익비','예상 도달','추가 상승','매수 가능 범위','추격매수 금지','진입 보류','가격 범위 내','체결 500건','동일 호가','매도 물량 흡수'))]
    if not blocks: out+=['5% 조건 후보 0건']
    for line in lines:
        if line.startswith(('모의 보유','V20 5% 독립 모의')): out.append(line)
    if full_text:
        out+=['','기존 별도 모의 연구 (5% 필터 미적용)']
        for l in full_text.splitlines():
            if l.startswith(('V18 병행 모의 연구','신규 모의진입','모의매매 종료')):
                out.append(l.replace('V18 병행 모의 연구','완화형'))
    out+=['','초기 신호: 다음 탐색까지 참고 · 호가 변동 가능','상세: /분석 종목명 · /추천 · /수익률']
    return '\n'.join(out)


def regular_bars(m, now, minutes, count, min_real, max_gap, recent_real=0):
    # Upbit omits intervals without trades. Fill only after an observed close;
    # synthetic intervals have zero volume/value and never create new highs.
    step=v.pd.Timedelta(minutes=minutes); end=now.floor(f'{minutes}min'); start=end-count*step
    rows=v.api(f'candles/minutes/{minutes}',market=m,count=200)
    by={v.pd.Timestamp(r['candle_date_time_utc'],tz='UTC'):r for r in rows}
    actual={t:r for t,r in by.items() if start<=t<end and t==t.floor(f'{minutes}min')}
    if len(actual)<min_real or (recent_real and sum(t>=end-6*step for t in actual)<recent_real):return None
    previous=[t for t in by if t<start]; last=float(by[max(previous)]['trade_price']) if previous else None
    result=[]; gap=0
    for i in range(count):
        t=start+i*step
        if t in actual:
            r=actual[t]; last=float(r['trade_price']); gap=0; result.append(dict(r, synthetic=False))
        else:
            gap+=1
            if last is None or gap>max_gap:return None
            result.append(dict(trade_price=last,high_price=last,low_price=last,candle_acc_trade_volume=0,candle_acc_trade_price=0,synthetic=True))
    if not all(math.isfinite(float(r[k])) and float(r[k])>0 for r in result for k in ('trade_price','high_price','low_price')):return None
    return result


def early(m,now):
    rows=regular_bars(m,now,5,48,24,6,4)
    if rows is None:return None
    # Keep low-liquidity and stale markets out; require trades in latest 10 min.
    if all(r['synthetic'] for r in rows[-2:]):return None
    p=[float(r['trade_price']) for r in rows]; vol=[float(r['candle_acc_trade_volume']) for r in rows]; cash=[float(r['candle_acc_trade_price']) for r in rows]
    hi=[float(r['high_price']) for r in rows]; lo=[float(r['low_price']) for r in rows]
    if min(p)<=0 or min(lo)<=0 or st.median([x for x in cash[:-6] if x>0] or [0])<=0: return None
    change=p[-1]/p[-7]-1; band=max(hi[-6:])/min(lo[-6:])-1
    prior=max(hi[-18:-6])/min(lo[-18:-6])-1
    ratio=st.mean(cash[-6:])/st.median([x for x in cash[:-6] if x>0]); obv=sum(vol[i]*(int(p[i]>p[i-1])-int(p[i]<p[i-1])) for i in range(len(p)-6,len(p)))/max(sum(vol[-6:]),1e-12)
    flags={'거래대금 증가':ratio>=1.3,'OBV 유입':obv>=.15,'변동성 수축':band<=prior*.75,'저점 상승':min(lo[-3:])>=min(lo[-6:-3]),'횡보':abs(change)<=.012 and band<=.025}
    return dict(m=m,real_bars=sum(not x['synthetic'] for x in rows),score=sum(flags.values()),flags=flags,ratio=ratio,obv=obv,change=change,px=p[-1],support=min(lo[-6:]),resistance=max(hi[-18:-6]))

def flow_sample(m,now):
    rows=v.api('trades/ticks',market=m,count=500)
    # One independent five-minute sample; no duplicate accumulation between runs.
    end=int(now.timestamp()*1000); start=end-300000
    unique={str(r['sequential_id']):r for r in rows if start<=int(r['timestamp'])<=end and r['ask_bid'] in ('ASK','BID')}
    data=sorted(unique.values(),key=lambda r:r['timestamp'])
    if len(data)<10: return None
    vals=[float(r['trade_price'])*float(r['trade_volume']) for r in data]
    total=sum(vals)
    if total<=0:return None
    buy=sum(a for a,r in zip(vals,data) if r['ask_bid']=='BID'); sell=total-buy
    threshold=max(1000000,st.median(vals)*5)
    large=[(a,r) for a,r in zip(vals,data) if a>=threshold]
    lb=sum(a for a,r in large if r['ask_bid']=='BID'); lt=sum(a for a,r in large)
    bins={int(r['timestamp'])//60000 for a,r in large if r['ask_bid']=='BID'}
    # If 500 rows hit the limit before covering the period, explicitly mark partial.
    partial=len(rows)>=500 and min(int(r['timestamp']) for r in rows)>start
    delta=float(data[-1]['trade_price'])/float(data[0]['trade_price'])-1
    return dict(n=len(data),buy=buy/total,cvd=buy-sell,net=(buy-sell)/total,large=lb/lt if lt else None,repeat=len(bins),partial=partial,absorb=(sell/total>=.55 and delta>=-.002),span=(data[-1]['timestamp']-data[0]['timestamp'])/1000)

def book(m):
    b=v.orderbooks([m]).get(m)
    if not b or abs(time.time()*1000-int(b['timestamp']))>45000: raise ValueError('stale book')
    u=b['orderbook_units']; ask=float(u[0]['ask_price']); bid=float(u[0]['bid_price'])
    if not 0<bid<=ask:raise ValueError('invalid book')
    levels={str(x['bid_price']):float(x['bid_size'])*float(x['bid_price']) for x in u[:5]}
    return dict(ask=ask,bid=bid,spread=(ask-bid)/((ask+bid)/2),levels=levels,at=time.time())

def wall_change(prev,b):
    # Only compare identical price levels still visible. Cannot prove cancellation/spoofing.
    if not prev or b['at']-prev.get('at',0)>900:return False
    a=prev.get('levels',{}); med=st.median(a.values()) if a else 0
    return any(x in b['levels'] and val>=max(3000000,3*med) and b['levels'][x]<.25*val for x,val in a.items())

def update_tracking(z,now):
    pending=z.setdefault('signals',[]); horizons=(5,15,30,60,1440)
    markets=sorted({r['m'] for r in pending if any(str(h) not in r['returns'] for h in horizons)})
    prices={}
    for i in range(0,len(markets),50):
        try:
            time.sleep(.2)
            prices.update({x['market']:float(x['trade_price']) for x in v.api('ticker',markets=','.join(markets[i:i+50]))})
        except Exception:pass
    for r in pending:
        age=(now-r['time'])/60; px=prices.get(r['m'])
        for h in horizons:
            k=str(h)
            if k in r['returns'] or age<h:continue
            # Never backfill missed checkpoints with much later prices.
            if age>h+10:r['returns'][k]=None
            elif px and r['px']>0:r['returns'][k]={'return':px/r['px']-1,'age_min':round(age,1)}
    z['signals']=[r for r in pending if now-r['time']<7*86400][-600:]

def stats_text(z):
    lines=[]
    for h in (5,15,30,60,1440):
        a=[r['returns'].get(str(h)) for r in z.get('signals',[])]; vals=[x['return'] for x in a if isinstance(x,dict)]
        lines.append(f'{h}분: {len(vals)}건 / 평균 {st.mean(vals):+.2%} / 상승 {sum(x>0 for x in vals)/len(vals):.0%}' if vals else f'{h}분: 관측 부족')
    return 'V20 신호 이후 가격 변화 (이전 버전 혼합, 체결·수수료 미반영, 7일 기록)\n'+'\n'.join(lines)

def exit_plan(r, entry, details=False):
    # Historical resistance scenario, not a forecast or a validated probability.
    fee=.0005
    net=lambda p:p*(1-fee)/(entry*(1+fee))-1
    stop=r['support']*.995
    if not 0<stop<entry or net(stop)<-.025: return None
    now=v.utcnow().floor('h')
    rows=regular_bars(r['m'],now,60,168,126,6)
    if rows is None:return None
    highs=[float(x['high_price']) for x in rows]; lows=[float(x['low_price']) for x in rows]
    # Require past 48h upward excursion, with low occurring before high.
    excursions=[max(highs[i+1:i+48])/lows[i]-1 for i in range(len(rows)-47) if lows[i]>0 and not rows[i]['synthetic']]
    if not excursions or max(excursions)<.05: return None
    # Use observed swing highs only, rather than multiplying entry by 1.10.
    levels=sorted(set(highs[i] for i in range(1,len(highs)-1) if not rows[i]['synthetic'] and highs[i]>=highs[i-1] and highs[i]>=highs[i+1] and highs[i]>entry))
    first=[p for p in levels if net(p)>=.03]
    if not first:return None
    t1=first[0]
    second=[p for p in levels if p>t1 and net(p)>=.05 and net(p)/(-net(stop))>=2]
    if not second:return None
    t2=second[0]
    lines=[f'매도 기준 (가상 진입 {v.fmt(entry)}원 / 수수료 편도 0.05% 가정)',
            f'1차 목표가 {v.fmt(t1)}원 ({net(t1):+.2%} 순수익 추정)',
            f'2차 목표가 {v.fmt(t2)}원 ({net(t2):+.2%} 순수익 추정)',
            f'손절가 {v.fmt(stop)}원 ({net(stop):+.2%} 추정)',
            f'손익비 {net(t2)/(-net(stop)):.1f}:1 / 과거 48시간 최대 상승폭 {max(excursions):.1%}',
            '예상 도달 시간·확률: 검증 부족 / 24시간 재평가, 48시간 이후 첫 확인 호가 청산',
            '추가 상승: 1차 50% 모의익절, 2차 도달 후 강한 수급이면 잔량 추적 (고점 대비 2% 하락 종료)']
    return (lines, dict(entry=entry, stop=stop, t1=t1, t2=t2)) if details else lines



# Independent V20 5% paper cohort. No private exchange API or live orders.
# All fills are hypothetical best quotes observed at scan time; slippage excluded.
FEE5=.0005
TRAIL5=.02
CAP5=5

def paper5(z):
    return z.setdefault('paper5', {'open':{}, 'closed':[], 'seen':{}})

def net5(entry, bid):
    return bid*(1-FEE5)/(entry*(1+FEE5))-1

def paper5_report(z):
    q=paper5(z); closed=q['closed']; vals=[x['net'] for x in closed]
    return ('V20 5% 독립 모의 | 보유 '+str(len(q['open']))+'건 / 종료 '+str(len(vals))+'건'+
            (f' / 평균 순수익 {st.mean(vals):+.2%} / 승률 {sum(x>0 for x in vals)/len(vals):.0%}' if vals else ' / 검증 부족'))

def paper5_step(p, bid, f, now):
    # Returns a status and whether the remaining hypothetical position closes.
    age=(now-p['time'])/3600
    p['peak']=max(p.get('peak',p['entry']),bid)
    strong=bool(f and not f['partial'] and f['buy']>=.55 and f['net']>=.10)
    weak=bool(f and not f['partial'] and f['buy']<.50)
    if bid<=p['stop']: return '손절 기준 도달',True
    if age>=48: return '48시간 제한 청산',True
    if f and not f['partial'] and f['buy']<.40 and f['net']<0: return '분배·이탈 의심 청산',True
    if p.get('trail'):
        if bid<=p['peak']*(1-TRAIL5): return '고점 대비 2% 하락 / 잔량 익절 또는 종료',True
        if weak: return '매수세 약화 / 잔량 종료',True
        return '추가 상승 추적' if strong else '추적 유지 / 수급 확인 필요',False
    first=False
    if bid>=p['t1'] and not p.get('first'):
        p['first']=True; p['realized']=.5*net5(p['entry'],bid); p['remaining']=.5; first=True
    if bid>=p['t2']:
        if strong:
            p['trail']=True; p['peak']=bid
            return ('1차 50% 모의익절 / ' if first else '')+'2차 도달 / 잔량 추가 상승 추적',False
        return '2차 도달 / 잔량 종료 (강한 수급 미확인)',True
    if weak and p.get('first'): return '1차 이후 매수세 약화 / 잔량 종료',True
    if first: return '1차 도달 / 50% 모의익절',False
    if weak: return '매수세 약화 / 매도 검토',False
    if age>=24: return '24시간 경과 / 재평가',False
    return '보유 관찰',False

def update_paper5(z, now):
    q=paper5(z); lines=[]
    for m,p in list(q['open'].items()):
        try:
            b=book(m); bid=b['bid']
            try: f=flow_sample(m,v.utcnow())
            except Exception: f=None
            status,close=paper5_step(p,bid,f,now)
            if close:
                profit=p.get('realized',0)+p.get('remaining',1)*net5(p['entry'],bid)
                q['closed'].append(dict(m=m,time=now,net=profit,reason=status)); del q['open'][m]
                status+=f' / 총 순수익 추정 {profit:+.2%}'
            lines.append(f'모의 보유 V20-5% {label(m)} | {status} | 매수호가 {v.fmt(bid)}원')
        except Exception: lines.append(f'모의 보유 V20-5% {label(m)} | 조회 실패 / 판단 보류')
    q['seen']={m:t for m,t in q['seen'].items() if now-t<48*3600}
    q['closed']=q['closed'][-1000:]
    return lines


def holding_alerts(s):
    # Existing paper positions only; no account access or order execution.
    lines=[]
    for group,positions in [('V17',s.get('open',{})),('V18',s.get('v18_relaxed',{}).get('open',{}))]:
        for m,p in positions.items():
            try:
                b=book(m); bid=b['bid']; f=flow_sample(m,v.utcnow())
                age=(v.utcnow()-v.pd.Timestamp(p['time'])).total_seconds()/3600
                if bid<=float(p['stop']): status='손절 기준 도달'
                elif bid>=float(p['t2']): status='2차 익절 기준 도달'
                elif age>=48: status='48시간 청산 기준 도달'
                elif bid>=float(p['t1']) and not p.get('first'): status='1차 익절 기준 도달'
                elif not f or f['partial']: status='수급 판단 보류 (표본 부족)'
                elif f['buy']<.40 and f['net']<0: status='분배·이탈 의심 / 매도 경고'
                elif f['buy']<.50: status='매수세 약화 / 매도 검토'
                elif age>=24: status='24시간 경과 / 재평가'
                else: status='보유 관찰'
                lines.append(f'모의 보유 {group} {label(m)} | {status} | 매수호가 {v.fmt(bid)}원 / 목표1 {v.fmt(p["t1"])} / 목표2 {v.fmt(p["t2"])} / 손절 {v.fmt(p["stop"])}')
            except Exception: lines.append(f'모의 보유 {group} {label(m)} | 조회 실패 / 판단 보류')
    return lines


def scan():
    now=v.utcnow(); epoch=now.timestamp(); s=v.load_state(); z=s.setdefault('v20',{}); hist=z.setdefault('watch',{}); update_tracking(z,epoch)
    paper_lines=update_paper5(z,epoch); q=paper5(z)
    candidates=[]; errors=Counter(); checked=0; analyzed=0; filled=0
    for m,info in NAMES.items():
        if v.warning(info):continue
        try:
            time.sleep(.20); r=early(m,now); checked+=1
            if r:
                analyzed+=1
                if r['real_bars']<48:filled+=1
            if r and (r['score']>=3 and r['flags']['횡보'] or m in hist and epoch-hist[m]['time']<1800):candidates.append(r)
            elif r is None:errors['거래봉 부족/저유동성']+=1
        except Exception:errors['캔들 조회']+=1
    candidates.sort(key=lambda r:(r['m'] in hist and epoch-hist[r['m']]['time']<900,r['score'],r['ratio']),reverse=True)
    try:btc=float(v.api('ticker',markets='KRW-BTC')[0]['signed_change_rate'])
    except Exception:btc=None
    out=[]
    for r in candidates[:16]:
        m=r['m']; prev=hist.get(m,{})
        try:
            time.sleep(.2); f=flow_sample(m,v.utcnow())
            if not f:errors['체결 표본 부족']+=1;continue
            b=book(m); px=b['ask']; consecutive=0<epoch-prev.get('time',0)<=900
            strong=f['buy']>=.55 and f['net']>=.10 and (f['repeat']>=2 or (f['large'] or 0)>=.55)
            early_ok=r['score']>=3 and r['flags']['횡보'] and (r['flags']['OBV 유입'] or f['absorb'])
            wall=wall_change(prev.get('book'),b)
            if f['buy']<.40:stage='분배·이탈 의심'
            elif px>r['resistance']*1.003 and strong:stage='상승 돌파 관찰'
            elif early_ok and strong and consecutive and prev.get('strong'):stage='매집 강화 의심'
            elif early_ok and strong:stage='초기 매집 의심'
            elif early_ok:stage='초기 관찰 (수급 확인 필요)'
            else:continue
            duration=(epoch-prev.get('since',epoch))/60 if consecutive and prev.get('stage')==stage else 0
            hist[m]={'time':epoch,'since':epoch-duration*60,'stage':stage,'strong':strong,'book':b}
            # Do not chase: reference range derived from completed bars, not shifted upward to current ask.
            lo=r['support']; hi=min(r['resistance'],r['px']*1.003)
            risk=hi<=lo or not lo<=px<=hi or b['spread']>.004 or (btc is not None and btc<-.03) or f['partial'] or wall
            if stage not in ('초기 매집 의심','매집 강화 의심'):continue
            out.append(dict(m=m,r=r,f=f,b=b,stage=stage,duration=duration,wall=wall,lo=lo,hi=hi,risk=risk))
        except Exception:errors['수급/호가 조회']+=1
    out.sort(key=lambda x:(x['stage']=='분배·이탈 의심',x['stage']=='매집 강화 의심',x['r']['score'],x['f']['net']),reverse=True)
    messages=[]
    for x in out:
        m=x['m']; r=x['r']; f=x['f']; stage=x['stage']
        try: b=book(m) # recheck immediately before composing alert
        except Exception:errors['발송 전 호가']+=1;continue
        px=b['ask']; lo=x['lo']; hi=x['hi']; risk=x['risk'] or not lo<=px<=hi or b['spread']>.004 or stage=='분배·이탈 의심'
        if risk:
            errors['진입 위험/범위 이탈']+=1;continue
        try:
            time.sleep(.2); result=exit_plan(r,px,details=True)
        except Exception:
            errors['상승 여력 데이터 조회']+=1;continue
        if not result:
            errors['5% 목표/손익비/과거 변동폭 미충족 또는 데이터 부족']+=1;continue
        plan,levels=result
        # Recheck quote after hourly history fetch; no stale hypothetical entry.
        try: fresh=book(m)
        except Exception: errors['진입 전 호가 조회']+=1;continue
        if fresh['ask']!=px or fresh['spread']>.004:
            errors['진입 전 호가 변동']+=1;continue
        large='표본 없음' if f['large'] is None else f"{f['large']:.1%}"
        text=f"{label(m)} | {stage} | {r['score']}/5\n매도호가 {v.fmt(px)}원 / 30분 {r['change']:+.2%}\n거래대금 {r['ratio']:.1f}배 / 매수 {f['buy']:.1%} / 대형매수 {large}\n표본 CVD(원화 순체결대금) {f['cvd']:+,.0f}원 / 대형매수 관측 {f['repeat']}개 분 / {f['n']}체결"
        text+=f"\n같은 단계 관측 {x['duration']:.0f}분 / 스프레드 {b['spread']:.2%}\n지지 {v.fmt(lo)} / 저항 {v.fmt(r['resistance'])}원"
        text+=f"\n실제 거래봉 {r['real_bars']}/48 (나머지 무거래 보정)"
        if hi>lo:
            text+=f"\n추천 매수가 (조건부) {v.fmt(lo)}~{v.fmt(hi)}원\n추격매수 금지: {v.fmt(hi)}원 초과"
            if lo<=px<=hi:
                text+='\n'+'\n'.join(plan)
            else:
                text+='\n매도 기준: 진입 범위 이탈로 산출 보류'
        else:text+='\n추천 매수가 없음'
        text+='\n'+('진입 보류/위험 확인' if risk else '가격 범위 내 (매수 확정 아님)')+' / 신호 유효 다음 탐색까지(최대 15분), 호가 변동 가능'
        if f['partial']:text+='\n체결 500건 제한: 5분 전체 미포함'
        if f['absorb']:text+='\n매도 물량 흡수 가능성'
        if x['wall']:text+='\n동일 호가 매수벽 감소: 체결/취소 구분 불가'
        messages.append(text)
        if m not in q['open'] and len(q['open'])<CAP5 and time.time()-q['seen'].get(m,0)>=24*3600:
            q['open'][m]=dict(levels,time=time.time(),peak=px,first=False,trail=False,remaining=1.,realized=0.)
            q['seen'][m]=time.time()
            paper_lines.append(f'모의 보유 V20-5% {label(m)} | 신규 모의진입 {v.fmt(px)}원')
        if stage in ('초기 매집 의심','매집 강화 의심','상승 돌파 관찰') and not any(a['m']==m and epoch-a['time']<1800 for a in z['signals']):
            z['signals'].append({'m':m,'time':time.time(),'px':px,'stage':stage,'returns':{}})
    z['watch']={m:r for m,r in hist.items() if epoch-r['time']<3600}; z['latest']=messages; z['latest_time']=now.isoformat(); v.save(s)
    return (f'V20 초기 매집 탐색 | {checked}종목 / 후보 {len(messages)}\nBTC 전일 대비 '+(f'{btc:+.2%}' if btc is not None else '조회 실패')+'\n데이터 제한: '+(', '.join(f'{k} {n}건' for k,n in errors.items()) or '없음')+f'\n분석 가능 {analyzed}종목 / 무거래봉 보정 {filled}종목'+'\n\n'+('\n\n'.join(messages) or '표시할 초기 신호 없음')+'\n\n'+paper5_report(z)+'\n'+'\n'.join(paper_lines))

def main():
    if not os.getenv('TELEGRAM_BOT_TOKEN') or not os.getenv('TELEGRAM_CHAT_ID'):raise SystemExit('텔레그램 환경변수 누락')
    NAMES.update({a['market']:a for a in v.api('market/all',is_details='true') if a['market'].startswith('KRW-')}); v.telegram=telegram
    # Extend existing authorized command handler without replacing its chat allowlist.
    previous_report=old.report
    old.report=lambda state: previous_report(state)+'\n\n'+stats_text(state.get('v20',{}))+'\n'+paper5_report(state.get('v20',{}))
    original_analysis=old.analysis
    def analysis(symbol,cost=None):
        # Accept Korean name as well as ticker for a unique KRW market.
        matches=[m[4:] for m,a in NAMES.items() if a.get('korean_name')==symbol]
        if len(matches)==1:symbol=matches[0]
        result=original_analysis(symbol,cost)
        m='KRW-'+symbol
        if m not in NAMES or v.warning(NAMES[m]):return result
        try:
            f=flow_sample(m,v.utcnow()); b=book(m)
            r=early(m,v.utcnow())
            plan=exit_plan(r,b['ask']) if r else None
            result+='\nV20 5% 목표 검토 (수급 진입 조건 별도): '+('\n'+'\n'.join(plan) if plan else '조건 미충족 또는 데이터 부족')
            if f:result+=f'\nV20 최근 체결 표본: 순체결대금 {f["cvd"]:+,.0f}원 / 매수 {f["buy"]:.1%} / 대형매수 관측 {f["repeat"]}개 분 / 최신 매도호가 {v.fmt(b["ask"])}원'+(' / 5분 일부 표본' if f['partial'] else '')
        except Exception:result+='\nV20 추가 수급 조회 실패'
        return result
    old.analysis=analysis
    # Extend /추천 output using the existing Telegram sender.
    def command_sender(text):
        if str(text).startswith('최근 관찰 후보'):
            z=v.load_state().get('v20',{})
            blocks=[b for b in z.get('latest',[]) if b and '추가 상승:' in b and '손익비 ' in b and any(t in b.splitlines()[0] for t in ('초기 매집 의심','매집 강화 의심'))]
            text='V20 매집 후보 | '+z.get('latest_time','기록 없음')+'\n'+('\n\n'.join(blocks[:3]) or '5% 조건 후보 0건')+'\n저장된 신호이며 현재 호가 재확인 필요'
        telegram(text)
    v.telegram=command_sender
    try:old.commands()
    finally:v.telegram=telegram; old.report=previous_report; old.analysis=original_analysis
    slot=int(v.utcnow().timestamp()//900)
    early_text=scan()
    s=v.load_state(); full_text=None
    if s.get('v20_last_full_slot')!=slot:
        captured=[]
        v.telegram=captured.append
        try:
            old.run_scan(); s=v.load_state(); s['v20_last_full_slot']=slot; v.save(s)
            full_text='\n'.join(map(str,captured))
        except Exception:
            telegram(compact_report(early_text)+'\n정밀 분석 실패: 실행 기록 확인')
            raise
        finally: v.telegram=telegram
    report=compact_report(early_text,full_text)
    alerts=holding_alerts(v.load_state())
    if alerts: report+='\n\n'+'\n'.join(alerts)
    telegram(report)

if __name__=='__main__':main()
