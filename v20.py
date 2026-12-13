"""V20 simple5: paper trading only. Existing scanner.py, v18.py and state retained."""
import os, re, time, statistics as st, math
from collections import Counter
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import v18 as old
import research_v1 as research
import indicator_research as ind
v=old.v
NAMES={}
SEND=v.telegram
FEE5=.0005
TRAIL5=.02
CAP5=5
AUDIT_VERSION="simple5-log-v1"
EXCLUDED_MARKETS=research.EXCLUDED_MARKETS
MARKET_ONLY=frozenset(research.STABLE)
NON_TRADE_MARKETS=EXCLUDED_MARKETS | MARKET_ONLY
EXCLUDED_NAMES={"비트토렌트","쎄타토큰","스테이터스네트워크토큰","BTT","THETA","SNT","KRW-BTT","KRW-THETA","KRW-SNT"}

def excluded_text(text):
    return any(name in str(text) for name in ("비트토렌트","쎄타토큰","스테이터스네트워크토큰")) or bool(re.search(r"(?<![A-Z0-9])(?:KRW-)?(?:BTT|THETA|SNT)(?![A-Z0-9])",str(text),re.I))

def market_only_text(text):
    for m in MARKET_ONLY:
        if re.search(r"(?<![A-Z0-9])(?:KRW-)?"+re.escape(m[4:])+r"(?![A-Z0-9])",str(text),re.I):
            return True
        name=NAMES.get(m,{}).get("korean_name")
        if name and name in str(text): return True
    return False

def archive_market_only(s,z,now):
    # Archive without inventing a fill or deleting historical results.
    for group in (s,s.get("v18_relaxed",{}),paper5(z),research_state(z)):
        for m,p in list(group.get("open",{}).items()):
            if m in MARKET_ONLY:
                group.setdefault("market_only_archive",[]).append(dict(market=m,position=p,archived_at=now,reason="stablecoin market context only; no simulated exit"))
                del group["open"][m]
        for m in MARKET_ONLY:
            group.get("watch",{}).pop(m,None)
    q=paper5(z)
    for key,p in list(q.get("exit_control_open",{}).items()):
        if p["market"] in MARKET_ONLY:
            q.setdefault("market_only_control_archive",{})[key]=dict(p,archived_at=now)
            del q["exit_control_open"][key]
    z["selective_watch"]=[m for m in z.get("selective_watch",list(q["open"])) if m not in MARKET_ONLY]
    for k in ("latest","latest_compact"):
        if k in z: z[k]=[x for x in z[k] if not market_only_text(x.get("text","") if isinstance(x,dict) else x)]

def archive_excluded(s,z,now):
    for group in (s,s.get("v18_relaxed",{}),paper5(z),research_state(z)):
        for m,p in list(group.get("open",{}).items()):
            if m in EXCLUDED_MARKETS:
                group.setdefault("excluded_archive",[]).append(dict(market=m,position=p,excluded_at=now,reason="user exclusion; no simulated exit"))
                del group["open"][m]
        for m in EXCLUDED_MARKETS:
            group.get("watch",{}).pop(m,None)
    q=paper5(z)
    for key,p in list(q.get("exit_control_open",{}).items()):
        if p["market"] in EXCLUDED_MARKETS:
            q.setdefault("excluded_control_archive",{})[key]=dict(p,excluded_at=now)
            del q["exit_control_open"][key]
    for k in ("latest", "latest_compact"):
        if k in z: z[k]=[x for x in z[k] if not excluded_text(x.get("text","") if isinstance(x,dict) else x)]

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
    bins={}
    for t in data:
        price=float(t['trade_price']); volume=float(t['trade_volume'])
        if ind.number(price) and ind.number(volume) and price>0 and volume>0:
            k=ind.price_bin(price); bins[k]=bins.get(k,0)+volume
    research_flow={} if partial else dict(cvd_ratio=(buy-sell)/total,cvd_price_move=delta,
        profile_poc_distance=ind.profile_distance(bins,float(data[-1]['trade_price'])))
    return dict(indicators=research_flow,n=len(data),buy=buy/total,cvd=buy-sell,net=(buy-sell)/total,large=lb/lt if lt else None,repeat=len(bins),partial=partial,absorb=(sell/total>=.55 and delta>=-.002),span=(data[-1]['timestamp']-data[0]['timestamp'])/1000)

class BookDataError(ValueError):
    pass

def validate_book(b, now):
    if not b: raise BookDataError('호가 응답 없음')
    try:
        ts=float(b['timestamp'])
        age=now-ts/1000
        if not math.isfinite(age) or abs(age)>45:
            raise BookDataError(f'호가 시각 지연({age:.0f}초)')
        u=b['orderbook_units']
        if not u: raise BookDataError('호가 잔량 데이터 없음')
        ask=float(u[0]['ask_price']); bid=float(u[0]['bid_price'])
        if not (math.isfinite(ask) and math.isfinite(bid) and 0<bid<=ask):
            raise BookDataError('비정상 호가')
        levels={str(x['bid_price']):float(x['bid_size'])*float(x['bid_price']) for x in u[:5]}
        if not all(math.isfinite(x) and x>=0 for x in levels.values()):
            raise BookDataError('비정상 호가 잔량')
        return dict(ask=ask,bid=bid,spread=(ask-bid)/((ask+bid)/2),levels=levels,at=now,book_at=ts/1000,bid_size=float(u[0]['bid_size']),ask_size=float(u[0]['ask_size']) if u[0].get('ask_size') is not None else None)
    except (KeyError,IndexError,TypeError) as exc:
        raise BookDataError('호가 응답 형식 오류') from exc

def book(m):
    for attempt in range(2):
        b=v.orderbooks([m]).get(m)
        try:
            return validate_book(b,time.time())
        except BookDataError as exc:
            if attempt==1: raise
            print('호가 재조회:',m,str(exc),flush=True)
            time.sleep(.8)

def record_lookup_failure(z,m,stage,exc,now):
    code=type(exc).__name__
    detail=str(exc) if isinstance(exc,BookDataError) else code
    errors=z.setdefault('lookup_errors',{})
    record=errors.setdefault(m,{'consecutive':0,'total':0})
    record.update(stage=stage,reason=detail,last_at=now,
        consecutive=record.get('consecutive',0)+1,total=record.get('total',0)+1)
    print('모의 조회 오류:',m,stage,detail,flush=True)
    return f'{stage}: {detail} / 연속 {record["consecutive"]}회'

def clear_lookup_failure(z,m):
    if m in z.get('lookup_errors',{}):
        z['lookup_errors'][m]['consecutive']=0


def paper5(z):
    return z.setdefault('paper5', {'open':{}, 'closed':[], 'seen':{}})

def audit_state(z):
    return z.setdefault('analysis_log', {'version':AUDIT_VERSION,'trades':[], 'scans':[]})

def entry_record(m,r,f,b,ctx,lev,ts):
    return dict(version=AUDIT_VERSION,market=m,entered_at=ts,market_regime=ctx['regime'],
        setup=lev.get("setup","simple5"),market_trends=ctx.get('trends',{}),entry=lev['entry'],stop=lev['stop'],t1=lev['t1'],t2=lev['t2'],
        upper=lev['upper'],fee_per_side=FEE5,spread=b['spread'],initial_bid=b['bid'],
        chart={k:r[k] for k in ('px','support','ratio','change','vwap','obv','rising','cash','real','range4')},
        flow={k:f[k] for k in ('n','buy','cvd','net','large','repeat','partial','absorb','span')},
        observed_max_bid=b['bid'],observed_min_bid=b['bid'],observations=1,last_observed_at=ts,
        entry_groups=research.entry_groups(r,f,b,ctx,ts),
        indicators=dict(r.get('indicators',{}),**f.get('indicators',{})))

def observe_trade(p,bid,f,now):
    a=p.setdefault('audit',dict(version='legacy-partial',entered_at=p['time'],entry=p['entry'],
        stop=p['stop'],t1=p['t1'],t2=p['t2'],entry_features_missing=True,observations=0))
    a['observed_max_bid']=max(a.get('observed_max_bid',bid),bid)
    a['observed_min_bid']=min(a.get('observed_min_bid',bid),bid)
    a['observations']+=1
    a['last_observed_at']=now
    return a

def net5(entry, bid):
    return bid*(1-FEE5)/(entry*(1+FEE5))-1

def paper5_step(p, bid, f, now):
    # Returns a status and whether the remaining hypothetical position closes.
    age=(now-p['time'])/3600
    p['peak']=max(p.get('peak',p['entry']),bid)
    strong=bool(f and usable_flow(f) and f['buy']>=.55 and f['net']>=.10)
    weak=bool(f and usable_flow(f) and f['buy']<.50)
    if bid<=p['stop']: return '손절 기준 도달',True
    if age>=48: return '48시간 제한 청산',True
    distribution=bool(f and usable_flow(f) and f['buy']<.40 and f['net']<0)
    if p.get('exit_policy')=='confirmed_v2' and not p.get('first') and not p.get('trail'):
        # A single five-minute imbalance is not sufficient to exit a swing trade.
        # Hard stop and the 48-hour deadline above remain unconditional.
        if distribution and not f.get('partial',True):
            prior=p.get('distribution_check')
            repeated=bool(prior and 300<=now-prior['at']<=2700)
            if age>=1 and repeated and bid<p['entry'] and bid<=prior['bid']:
                return '연속 분배·가격 약세 확인 청산',True
            if not prior or now-prior['at']>=300:
                p['distribution_check']={'at':now,'bid':bid}
        else:
            p.pop('distribution_check',None)
    elif distribution:
        return '분배·이탈 의심 청산',True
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

def update_exit_controls(q, observations, now):
    # Identical paper entries, original exit rules, separate ledger; never send alerts or orders.
    active=q.setdefault('exit_control_open',{})
    closed=q.setdefault('exit_control_closed',[])
    for key,p in list(active.items()):
        m=p['market']
        try:
            if m not in observations:
                b=book(m)
                try: f=flow_sample(m,v.utcnow())
                except Exception: f=None
                observations[m]=(b['bid'],f)
            bid,f=observations[m]
            status,done=paper5_step(p,bid,f,now)
            if done:
                profit=p.get('realized',0)+p.get('remaining',1)*net5(p['entry'],bid)
                closed.append(dict(pair_id=key,m=m,entry=p['entry'],entered_at=p['time'],time=now,
                    net=profit,reason=status,exit_policy='original_v1',holding_minutes=(now-p['time'])/60))
                del active[key]
        except Exception as exc:
            print('Exit control observation failed:',m,type(exc).__name__)

def update_paper5(z, now, ctx=None):
    q=paper5(z); lines=[]; observations={}
    for m,p in list(q['open'].items()):
        stage='호가'
        try:
            b=book(m); bid=b['bid']
            try: f=flow_sample(m,v.utcnow())
            except Exception as exc:
                print('체결 조회 실패:',m,type(exc).__name__,flush=True); f=None
            observations[m]=(bid,f)
            stage='모의 상태 처리'
            a=observe_trade(p,bid,f,now); was_first=bool(p.get('first')); was_trail=bool(p.get('trail'))
            status,close=paper5_step(p,bid,f,now)
            if not was_first and p.get('first'): a['first_exit']={'at':now,'bid':bid,'fraction':.5,'net_contribution':p['realized']}
            if bid>=p['t2'] and 'target2_observed' not in a: a['target2_observed']={'at':now,'bid':bid}
            if not was_trail and p.get('trail'): a['trail_started_at']=now
            if ctx and ctx['regime']=='급락' and not close: status+=' / 시장 급락 위험 경고'
            if close:
                profit=p.get('realized',0)+p.get('remaining',1)*net5(p['entry'],bid)
                audit_state(z)['trades'].append(dict(a,market=m,exited_at=now,exit_bid=bid,
                    holding_minutes=(now-p['time'])/60,exit_reason=status,net_return=profit,
                    exit_market_regime=ctx['regime'] if ctx else None,exit_market_trends=ctx.get('trends',{}) if ctx else {},
                    exit_flow=f,remaining_at_exit=p.get('remaining',1),strategy=p.get('strategy','legacy'),
                    observed_mfe=net5(p['entry'],a['observed_max_bid']),observed_mae=net5(p['entry'],a['observed_min_bid']),
                    exit_policy=p.get('exit_policy','original_v1'),pair_id=p.get('pair_id')))
                q['closed'].append(dict(m=m,time=now,net=profit,reason=status,strategy=p.get('strategy','legacy'),exit_policy=p.get('exit_policy','original_v1'),pair_id=p.get('pair_id'))); del q['open'][m]
                status+=f' / 총 순수익 추정 {profit:+.2%}'
            ret=p.get('realized',0)+p.get('remaining',1)*net5(p['entry'],bid)
            lines.append(f'모의 보유 V20-5% {label(m)} | {status} | 매수호가 {v.fmt(bid)}원 / 순수익 추정 {ret:+.2%}')
            clear_lookup_failure(z,m)
        except Exception as exc:
            detail=record_lookup_failure(z,m,stage,exc,now)
            # Keep every failure, notify initially, then only persistent failures every four hours.
            record=z['lookup_errors'][m]
            if not record.get('last_alert_at') or (record['consecutive']>=3 and now-record['last_alert_at']>=4*3600):
                lines.append(f'모의 보유 V20-5% {label(m)} | 조회 실패({detail}) / 판단 보류')
                record['last_alert_at']=now
    update_exit_controls(q,observations,now)
    q['seen']={m:t for m,t in q['seen'].items() if now-t<48*3600}
    q['closed']=q['closed'][-1000:]
    return lines

def research_state(z):
    return z.setdefault('tech_research',{'open':{},'closed':[],'seen':{}})

def research_update(z,now,ctx):
    q=research_state(z); lines=[]
    for m,p in list(q['open'].items()):
        try:
            b=book(m); bid=b['bid']
            try:f=flow_sample(m,v.utcnow())
            except Exception:f=None
            status,close=paper5_step(p,bid,f,now)
            if ctx['regime']=='급락' and not close:status+=' / 시장 급락 주의'
            ret=p.get('realized',0)+p.get('remaining',1)*net5(p['entry'],bid)
            if close:
                q['closed'].append(dict(m=m,time=now,net=ret,reason=status,strategy='legacy-tech'));del q['open'][m]
            lines.append(f"실험 모의 {label(m)} | {status} / 순수익 추정 {ret:+.2%}")
        except Exception:lines.append(f'실험 모의 {label(m)} | 조회 실패')
    q['closed']=q['closed'][-1000:];q['seen']={m:t for m,t in q['seen'].items() if now-t<48*3600}
    return lines


def usable_flow(f):
    return bool(f and f['n']>=10 and (not f['partial'] or (f['n']>=100 and f['span']>=30)))

# KRW price units, Upbit developer documentation (2025-07-31 policy).
def tick_round(price, up):
    p=Decimal(str(price))
    units=[('1000000','1000'),('500000','500'),('100000','100'),('50000','50'),('10000','10'),('5000','5'),('100','1'),('10','0.1'),('1','0.01'),('0.1','0.001'),('0.01','0.0001'),('0.001','0.00001'),('0.0001','0.000001'),('0.00001','0.0000001'),('0','0.00000001')]
    for floor,unit in units:
        if p>=Decimal(floor):
            u=Decimal(unit); return float((p/u).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)*u)
    raise ValueError('negative price')

def fmt(p):
    return f'{p:,.8f}'.rstrip('0').rstrip('.')

def market_context(now):
    trends={}; lines=[]
    for m in ('KRW-BTC','KRW-ETH'):
        try:
            time.sleep(.2); rows=regular_bars(m,now,5,49,45,2)
            if rows is None: raise ValueError('missing bars')
            p=[float(r['trade_price']) for r in rows]
            t=[p[-1]/p[-1-n]-1 for n in (3,12,48)]; trends[m]=t
            lines.append(m[4:]+': 15분/1시간/4시간 '+' / '.join(f'{x:+.2%}' for x in t))
        except Exception: lines.append(m[4:]+': 데이터 부족')
    if any(t[0]<=-.012 or t[1]<=-.025 for t in trends.values()): regime='급락'
    elif len(trends)<2: regime='데이터 부족'
    elif all(t[1]<0 for t in trends.values()): regime='하락'
    elif all(t[1]>0 for t in trends.values()): regime='상승'
    else: regime='혼조'
    return dict(regime=regime,lines=lines,trends=trends,at=time.time())

def early(m,now):
    rows=regular_bars(m,now,5,48,24,6,4)
    if rows is None or all(r['synthetic'] for r in rows[-2:]): return None
    p=[float(r['trade_price']) for r in rows]; cash=[float(r['candle_acc_trade_price']) for r in rows]; vol=[float(r['candle_acc_trade_volume']) for r in rows]
    lo=[float(r['low_price']) for r in rows]; hi=[float(r['high_price']) for r in rows]
    baseline=st.mean(cash[:-6]); ratio=st.mean(cash[-6:])/baseline if baseline>0 else 0
    vw=sum(cash[-12:])/sum(vol[-12:]) if sum(vol[-12:])>0 else 0
    ch=p[-1]/p[-7]-1
    obv=sum(vol[i]*(int(p[i]>p[i-1])-int(p[i]<p[i-1])) for i in range(42,48))/max(sum(vol[-6:]),1e-12)
    indicators=ind.candle_features(p,hi,lo,vol) if sum(not r['synthetic'] for r in rows[-40:])>=32 else {}
    return dict(indicators=indicators,m=m,px=p[-1],support=min(lo[-6:]),ratio=ratio,change=ch,vwap=vw,obv=obv,rising=min(lo[-3:])>=min(lo[-6:-3]),cash=sum(cash[-6:]),real=sum(not r['synthetic'] for r in rows),range4=max(hi)/min(lo)-1,
        recent_support=min(lo[-3:]),recent_high=max(hi[-6:]))

def precheck(r):
    # Research defaults, not backtested; minimum 30-minute KRW turnover 10m.
    if r['cash']<10_000_000: return '거래대금 부족'
    if r['ratio']<1.2: return '거래대금 증가 부족'
    if not -.005<=r['change']<=.025: return '하락/급등 추격 제외'
    if not (r['rising'] or r['obv']>0): return '가격/수급 흐름 미달'
    return None

def assess(r,f,b,ctx):
    if r['m'] in EXCLUDED_MARKETS: return None,'사용자 지정 제외'
    if r['m'] in MARKET_ONLY: return None,'스테이블코인 시장 관찰 전용'
    if ctx['regime'] in ('급락','데이터 부족'): return None,'시장 급락/데이터 부족'
    if not usable_flow(f): return None,'체결 표본 부족'
    if f['buy']<(.60 if ctx['regime']=='하락' else .55): return None,'매수세 부족/분배 의심'
    px=b['ask']
    if b['spread']>.004: return None,'스프레드 초과'
    upper=tick_round(min(r['px']*1.005,r['vwap']*1.02),False)
    stop=tick_round(r['support']*.995,False)
    if not 0<stop<px<=upper: return None,'가격 범위 이탈'
    # Targets are hypothetical net return thresholds, NOT predicted attainable prices.
    t1=tick_round(px*(1+FEE5)/(1-FEE5)*1.03,True)
    t2=tick_round(px*(1+FEE5)/(1-FEE5)*1.05,True)
    risk=-net5(px,stop)
    if not 0<risk<=.025 or net5(px,t2)/risk<2: return None,'손절 위험/손익비 미달'
    return dict(entry=px,stop=stop,t1=t1,t2=t2,upper=upper),None

def breakout_chart(r):
    return bool(r and r["m"] not in NON_TRADE_MARKETS and .03<=r["change"]<=.15
        and r["cash"]>=20_000_000 and r["ratio"]>=2 and r["obv"]>0 and r["rising"]
        and r.get("recent_high",0)>0 and r["px"]>=r["recent_high"]*.99
        and r.get("recent_support",0)>0)

def candidate_precheck(r):
    return None if breakout_chart(r) else precheck(r)

def assess_candidate(r,f,b,ctx):
    if not breakout_chart(r): return assess(r,f,b,ctx)
    if ctx["regime"] in ("급락","데이터 부족"): return None,"시장 위험"
    if not usable_flow(f) or f["partial"] or f["n"]<15 or f["buy"]<.70 or f["net"]<.40:
        return None,"급등 후 추가 수급 부족"
    if not 0<=b["spread"]<=.003: return None,"급등 후 스프레드 초과"
    px=b["ask"]; upper=tick_round(min(r["px"]*1.005,r["recent_high"]*1.005),False)
    stop=tick_round(r["recent_support"]*.995,False)
    if not 0<stop<b["bid"]<=px<=upper: return None,"급등 후 추격 위험"
    t1=tick_round(px*(1+FEE5)/(1-FEE5)*1.03,True)
    t2=tick_round(px*(1+FEE5)/(1-FEE5)*1.05,True)
    risk=-net5(px,stop)
    if not 0<risk<=.025 or net5(px,t2)/risk<2: return None,"급등 후 손절 위험"
    return dict(entry=px,stop=stop,t1=t1,t2=t2,upper=upper,setup="breakout5"),None

def summary(z):
    q=paper5(z); vals=[x['net'] for x in q['closed'] if x.get('strategy')=='simple5' and x.get('m') not in NON_TRADE_MARKETS]
    active=sum(p.get('strategy')=='simple5' for m,p in q['open'].items() if m not in NON_TRADE_MARKETS)
    primary=f'간결형 모의 | 보유 {active} / 종료 {len(vals)}'+(f' / 평균 {st.mean(vals):+.2%} / 승률 {sum(x>0 for x in vals)/len(vals):.0%}' if vals else ' / 검증 부족')
    surge=[x["net"] for x in q["closed"] if x.get("strategy")=="breakout5" and x.get("m") not in NON_TRADE_MARKETS]
    held=sum(p.get("strategy")=="breakout5" for m,p in q["open"].items() if m not in NON_TRADE_MARKETS)
    return primary+f"\n급등 지속형 모의 | 보유 {held} / 종료 {len(surge)}"+(f" / 평균 {st.mean(surge):+.2%} / 승률 {sum(x>0 for x in surge)/len(surge):.0%}" if surge else " / 검증 부족")

def entry_range_text(lev):
    # Display only: current observed ask to existing chase ceiling, capped by
    # the 2.5% net stop risk and 2:1 reward/risk at the fixed displayed targets.
    p=lev['entry']; k=(1-FEE5)/(1+FEE5)
    ceiling=min(lev['upper'], k*lev['stop']/.975,
                k*(lev['t2']+2*lev['stop'])/3)
    hi=max(p,tick_round(ceiling,False))
    price=f"{fmt(p)}~{fmt(hi)}원" if hi>p else f"{fmt(p)}원 (범위 여유 없음)"
    return f"추천 매수가: {price} (조건부) / {fmt(hi)}원 초과 금지"


def target_reference(lev):
    return f"수익률 기준 {fmt(lev['entry'])}원 · 다른 진입가 재확인"


def describe(r,f,lev):
    p=lev['entry']; stop=lev['stop']; t1=lev['t1']; t2=lev['t2']
    return (f"{label(r['m'])} | 매집 가능성 (모의 후보)\n거래대금 {r['ratio']:.1f}배 / 매수 {f['buy']:.1%} / 30분 {r['change']:+.2%}"
        + (' / 일부 체결 표본' if f['partial'] else '')
        + f"\n{entry_range_text(lev)}\n1차 {fmt(t1)}원 ({net5(p,t1):+.2%}) / 2차 {fmt(t2)}원 ({net5(p,t2):+.2%})\n손절 {fmt(stop)}원 ({net5(p,stop):+.2%}) / 2차 손익비 {net5(p,t2)/-net5(p,stop):.1f}:1\n{target_reference(lev)}\n목표는 가상 기준, 도달 확률·시간 미검증")

def compact_candidate(m,lev,status):
    p=lev['entry']; t1=lev['t1']; t2=lev['t2']; stop=lev['stop']
    return (f"{label(m)} | {status}\n"
            f"{entry_range_text(lev)}\n"
            f"1차 목표가: {fmt(t1)}원 ({net5(p,t1):+.2%})\n"
            f"2차 목표가: {fmt(t2)}원 ({net5(p,t2):+.2%})\n"
            f"손절가: {fmt(stop)}원 ({net5(p,stop):+.2%})\n"
            f"{target_reference(lev)}")


def compact_events(events):
    # Do not suppress exit/risk alerts; omit routine hold and duplicate entry lines.
    result=[]
    for line in events:
        if line.startswith('신규 모의 '): continue
        if not any(k in line for k in ('청산','종료','익절','매도','손절','위험','급락','주의','조회 실패','판단 보류','재평가','2차 도달','추적 유지')): continue
        if line.startswith('모의 보유 V20-5% '):
            line=line.removeprefix('모의 보유 V20-5% ').split(' | 매수호가',1)[0]
        result.append(line)
    return result


def strong_setup(a):
    """Fixed, conservative research gate; not a calibrated probability."""
    try:
        f=a["flow"]; r=a["chart"]
        if a.get("setup")=="breakout5":
            return (not f["partial"] and f["n"]>=15 and f["buy"]>=.70 and f["net"]>=.40
                    and r["ratio"]>=2 and r["obv"]>0 and r["rising"]
                    and .03<=r["change"]<=.15 and 0<=a["spread"]<=.003)
        return (not f["partial"] and f["n"]>=15 and f["buy"]>=.65 and f["net"]>=.20
                and r["ratio"]>=1.5 and r["obv"]>0 and r["rising"]
                and -.003<=r["change"]<=.02 and 0<=a["spread"]<=.003)
    except (KeyError,TypeError,ValueError):
        return False

def alert_policy(z,a,now):
    if not strong_setup(a): return dict(status="hold",reason="진입 품질 기준 미충족")
    setup=a.get('setup','simple5')
    # Evaluate fully elapsed 48h entry cohorts; fast exits must not qualify
    # while slower outcomes from the same cohort are still unresolved.
    def eligible(t, strategy, policy):
        entered=t.get('entered_at')
        return (policy=='confirmed_v2' and strategy==setup
                and t.get('market') not in NON_TRADE_MARKETS
                and t.get('market_regime')==a.get('market_regime')
                and isinstance(entered,(int,float)) and 48*3600<=now-entered<=30*86400
                and strong_setup(t))
    cohort=[t for t in z.get('analysis_log',{}).get('trades',[])
            if eligible(t,t.get('strategy'),t.get('exit_policy'))]
    completed=[t for t in cohort if isinstance(t.get('exited_at'),(int,float))
               and t['entered_at']<=t['exited_at']<=now
               and isinstance(t.get('net_return'),(int,float)) and math.isfinite(t['net_return'])]
    closed_ids={t.get('pair_id') for t in cohort if t.get('pair_id')}
    unresolved=sum(1 for p in z.get('paper5',{}).get('open',{}).values()
                   if p.get('pair_id') not in closed_ids
                   and eligible(p.get('audit',{}),p.get('strategy'),p.get('exit_policy')))
    n=len(cohort)+unresolved
    completed.sort(key=lambda t:t['entered_at'])
    count=len(completed)
    # Preserve original returns; apply a separate execution-cost stress test.
    stressed=[(1+t['net_return'])*.999/1.001-1 for t in completed]
    avg=st.mean(t['net_return'] for t in completed) if count else None
    stress_avg=st.mean(stressed) if count else None
    wins=sum(x>0 for x in stressed)
    hit=sum(bool(t.get('first_exit')) for t in completed)/n if n else 0
    result=dict(n=count,cohort_n=n,wins=wins,avg=avg,stress_avg=stress_avg,first_rate=hit)
    holds=z.setdefault("adaptive_holds_v1",{})
    key=setup+":"+str(a.get("market_regime"))
    reason=None
    if n>=10 and count<.9*n:
        reason="검증 완료율 부족"
    elif (count>=10 and stress_avg<=0) or (count>=5 and all(x<0 for x in stressed[-5:])):
        reason="비용 반영 평균 손실 또는 최근 5건 연속 손실"
    if reason:
        holds.setdefault(key,{"held_at":now,"reason":reason})
        return dict(result,status="hold",reason=reason)
    confirmed=False
    if count>=30 and count>=.9*n and stress_avg>0:
        p=wins/n
        k=1.96
        lower=(p+k*k/(2*n)-k*math.sqrt((p*(1-p)+k*k/(4*n))/n))/(1+k*k/n)
        confirmed=p>=.60 and lower>=.50 and hit>=.50
    if key in holds:
        held_at=holds[key]["held_at"]
        fresh=[t for t in completed if t["entered_at"]>held_at]
        fresh_n=sum(t["entered_at"]>held_at for t in cohort)
        fresh_n+=sum(1 for p in z.get("paper5",{}).get("open",{}).values()
                     if p.get("pair_id") not in closed_ids
                     and eligible(p.get("audit",{}),p.get("strategy"),p.get("exit_policy"))
                     and p["audit"]["entered_at"]>held_at)
        new_stress=[(1+t["net_return"])*.999/1.001-1 for t in fresh]
        recovery=(len(new_stress)>=10 and len(new_stress)>=.9*fresh_n
                  and st.mean(new_stress)>0 and sum(x>0 for x in new_stress)>=.60*fresh_n
                  and not all(x<0 for x in new_stress[-5:]))
        if not (confirmed and recovery):
            return dict(result,status="hold",reason="보류 유지 · 신규 회복 검증 부족")
        del holds[key]
    if confirmed:
        return dict(result,status="confirmed",reason="통계 기준 충족")
    return dict(result,status="provisional",reason="조건부 모의 후보 · 검증 중")

def alert_evidence(z,a,now):
    result=alert_policy(z,a,now)
    return result if result['status']=="confirmed" else None


INTEREST_COOLDOWN=6*3600
INTEREST_VALID=3600
INTEREST_HOURLY_CAP=4

def interest_setup(r,f,b,ctx):
    """Observation only: no historical win probability is implied."""
    try:
        if r["m"] in NON_TRADE_MARKETS or ctx["regime"] in ("급락","데이터 부족"):
            return None
        if breakout_chart(r):
            lev,_=assess_candidate(r,f,b,ctx)
            return dict(lev,ceiling=lev["upper"]) if lev else None
        if precheck(r) or not usable_flow(f): return None
        if f["buy"]<(.60 if ctx["regime"]=="하락" else .55) or f["net"]<.10:
            return None
        if not 0<=b["spread"]<=.004: return None
        upper=tick_round(min(r["px"]*1.005,r["vwap"]*1.02),False)
        stop=tick_round(r["support"]*.995,False)
        if not 0<stop<b["bid"]<=b["ask"]<=upper: return None
        return dict(entry=b["ask"],ceiling=upper,stop=stop)
    except (KeyError,TypeError,ValueError,ArithmeticError):
        return None

def trend_rejection(closes, highs, lows, mid):
    """Provisional alert-only gate: completed 1m candles and current midpoint."""
    if (min(len(closes),len(highs),len(lows)) < 30
            or not all(math.isfinite(x) and x > 0 for x in list(closes)+list(highs)+list(lows)+[mid])):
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


def alert_trend_reason(m, original=None):
    """Final alert/command guard, independent of historical paper entries."""
    try:
        rows=regular_bars(m,v.utcnow(),1,30,24,2,6)
        if not rows or any(rows[-n].get("synthetic") for n in (1,2,3,4,5,6,15,30)):
            return "최신 분봉 부족"
        b=book(m)
        if not 0<=time.time()-b["book_at"]<=15:
            return "최신 호가 지연"
        if original and not original["stop"]<b["bid"]<=b["ask"]<=original["upper"]:
            return "현재 가격 범위 이탈"
        reason=trend_rejection([float(r["trade_price"]) for r in rows],
            [float(r["high_price"]) for r in rows],[float(r["low_price"]) for r in rows],
            (b["ask"]+b["bid"])/2)
        if reason:
            return "급등 후 하락 또는 단기 약세" if reason!="data" else "최신 분봉 부족"
        f=flow_sample(m,v.utcnow())
        if not usable_flow(f) or f["buy"]<.55 or f["net"]<.10:
            return "매수세 약화/분배 의심"
        fresh=book(m)
        if not 0<=time.time()-fresh["book_at"]<=15 or fresh["bid"]<b["bid"]*.997:
            return "재검증 중 가격 약화"
        if original and not original["stop"]<fresh["bid"]<=fresh["ask"]<=original["upper"]:
            return "현재 가격 범위 이탈"
        if fresh["spread"]>.003:
            return "스프레드 초과"
        return None
    except Exception:
        return "최신 추세 조회 실패"


def interest_history(z,now):
    return [x for x in z.get("interest_alerts",[]) if 0<=now-x["at"]<=86400
            and x["m"] not in NON_TRADE_MARKETS]

def interest_note(m,levels,lev,upgrade=False):
    title=("관심 후보 · 급등 후 추가 상승 조건 (검증 부족)" if lev and lev.get("setup")=="breakout5" else
           "관심 후보 · 새로운 진입 조건 (검증 부족)" if upgrade else "관심 후보 · 초기 매집 추정 (검증 부족)")
    if lev:
        return (compact_candidate(m,lev,title).replace("추천 매수가:","관찰 가격대:")
                +"\n관찰 유효 1시간 · 목표가 가상 기준 · 수익 확률 미검증 · 매수 추천 아님")
    return (label(m)+" | "+title+"\n관찰가 "+fmt(levels["entry"])+"원 / "+fmt(levels["ceiling"])+"원 초과 추격 금지"
            +"\n관찰 유효 1시간 · 매수 조건 미충족 · 진입 대기")

def select_interest(z,candidates,priority,now):
    """Bound noisy observation pushes, not research collection or priority alerts."""
    history=interest_history(z,now)
    hourly=sum(0<=now-x["at"]<3600 for x in history)
    latest={}
    for x in history: latest[x["m"]]=x
    for x in alert_history(z,now):
        if x["m"] not in latest or x["at"]>=latest[x["m"]]["at"]:
            latest[x["m"]]=dict(x,stage=3)
    out=[]
    for a in sorted(candidates,key=lambda a:(a["stage"],a["score"]),reverse=True):
        if len(out)>=2: break
        m=a["m"]
        if m in priority or m in NON_TRADE_MARKETS: continue
        if not 0<=now-a["at"]<=120: continue
        prev=latest.get(m)
        recent=prev and now-prev["at"]<INTEREST_COOLDOWN
        upgrade=bool(recent and prev["stage"]==1 and a["stage"]==2
                     and now-prev["at"]<=INTEREST_VALID
                     and a["levels"]["entry"]<=prev["levels"]["ceiling"]
                     and a["levels"]["entry"]>prev["levels"]["stop"])
        fresh_episode=bool(a["stage"]==2 and a.get("episode") and (not prev or a["episode"]!=prev.get("episode"))
                           and (not prev or now-prev["at"]>=300))
        if recent and not upgrade and not fresh_episode: continue
        if hourly>=INTEREST_HOURLY_CAP and not fresh_episode: continue
        upgrade=upgrade or bool(prev and fresh_episode)
        item=dict(m=m,at=now,stage=a["stage"],levels=a["levels"],episode=a.get("episode"))
        history.append(item); latest[m]=item; hourly+=1
        out.append(dict(new=True,text=interest_note(m,a["levels"],a["lev"],upgrade)))
    z["interest_alerts"]=history
    return out

def alert_history(z,now):
    return [x for x in z.get("selective_alerts",[]) if 0<=now-x["at"]<=86400
            and x["m"] not in NON_TRADE_MARKETS]

def missed_alerts(s):
    z=s.get("v20",{}); now=time.time()
    recent=sorted([dict(x,stage=3) for x in alert_history(z,now)]+interest_history(z,now),key=lambda x:x["at"])
    if not recent:
        return "최근 24시간 놓친 알림: 우선·관심 후보 없음. 연구 및 모의매매는 계속 진행 중."
    seen=set(); rows=[]
    ctx=market_context(v.utcnow())
    for item in sorted(recent,key=lambda x:(x.get("stage",3)==3,x["at"]),reverse=True):
        if len(rows)>=5: break
        m=item["m"]
        if m in seen: continue
        seen.add(m)
        lev=item["levels"]; p=paper5(z)["open"].get(m)
        prefix=label(m)+" | 최초 "+v.pd.Timestamp(item["at"],unit="s",tz="UTC").tz_convert("Asia/Seoul").strftime("%m/%d %H:%M")
        try:
            if m not in NAMES or v.warning(NAMES[m]):
                rows.append(prefix+" / 신규 진입 제외"); continue
            b=book(m)
            if item.get("stage",3)<3:
                if b["ask"]>lev["ceiling"] or b["bid"]<=lev["stop"]:
                    rows.append(prefix+" / 관심 후보 / 현재 "+fmt(b["ask"])+"원 / 가격 이탈·추격 금지"); continue
                r=early(m,v.utcnow()); f=flow_sample(m,v.utcnow()); b=book(m)
                if time.time()-ctx["at"]>120: ctx=market_context(v.utcnow())
                if b["ask"]>lev["ceiling"] or b["bid"]<=lev["stop"]:
                    rows.append(prefix+" / 관심 후보 / 가격 이탈·추격 금지"); continue
                observed=interest_setup(r,f,b,ctx) if r else None
                if not observed:
                    rows.append(prefix+" / 관심 후보 / 현재 조건 미충족"); continue
                if alert_trend_reason(m,dict(stop=lev["stop"],upper=lev["ceiling"])):
                    rows.append(prefix+" / 신규 진입 보류 · 현재 추세 재검증 미통과"); continue
                fresh,_=assess_candidate(r,f,b,ctx)
                if fresh: fresh["upper"]=min(fresh["upper"],lev["ceiling"])
                observed["ceiling"]=min(observed["ceiling"],lev["ceiling"])
                age_note=" / 기존 신호 만료, 현재 조건 재관측" if now-item["at"]>INTEREST_VALID else " / 현재 조건 재확인"
                rows.append(prefix+age_note+"\n"+interest_note(m,observed,fresh)); continue
            if not p or p.get("time")!=item["at"] or p.get("first") or p.get("trail"):
                rows.append(prefix+" / 기존 모의 종료·목표 도달 또는 신호 만료"); continue
            if b["ask"]>lev["ceiling"] or b["bid"]<=lev["stop"]:
                rows.append(prefix+" / 현재 "+fmt(b["ask"])+"원 / 가격 이탈·추격 금지"); continue
            r=early(m,v.utcnow()); f=flow_sample(m,v.utcnow()); b=book(m)
            if time.time()-ctx["at"]>120: ctx=market_context(v.utcnow())
            if b["ask"]>lev["ceiling"] or b["bid"]<=lev["stop"]:
                rows.append(prefix+" / 현재 "+fmt(b["ask"])+"원 / 가격 이탈·추격 금지"); continue
            fresh,reason=assess_candidate(r,f,b,ctx) if r and not candidate_precheck(r) else (None,"조건 미달")
            if not fresh or not alert_evidence(z,entry_record(m,r,f,b,ctx,fresh,now),now):
                rows.append(prefix+" / 현재 "+fmt(b["ask"])+"원 / 재검증 미통과"); continue
            fresh["upper"]=min(fresh["upper"],lev["ceiling"])
            if alert_trend_reason(m,fresh):
                rows.append(prefix+" / 신규 진입 보류 · 현재 추세 재검증 미통과"); continue
            rows.append(prefix+" / 현재 조건 재충족 (모의 후보)\n"+compact_candidate(m,fresh,"재확인"))
        except Exception:
            rows.append(prefix+" / 최신 조회 실패·판단 보류")
    return "최근 24시간 놓친 알림 재확인 (모의, 우선 후보부터 최대 5종목)\n\n"+"\n\n".join(rows[:5])+"\n과거 관측 결과이며 미래 수익 보장 없음 · 실제 주문 없음"

def compact_notification(ctx,compact,events):
    blocks=[x['text'] for x in compact if x['new']]
    # No ordinary hold, routine risk commentary, no-candidate or research pushes.
    alerts=compact_events([e for e in events if not e.startswith("실험 모의 ")
        and not e.startswith("신규 모의 ") and any(k in e for k in ("청산","종료","손절","모의익절","2차 도달","조회 실패"))])
    if alerts: blocks.append("모의 보유 변동\n"+"\n".join(alerts))
    if not blocks: return ""
    return "V20 선별 알림 (모의)\n\n"+"\n\n".join(blocks)+"\n\n과거 통계이며 수익 보장 없음 · 실제 주문 없음"


def publish_tracking(receipts, announced, path=None):
    import json
    from pathlib import Path
    if not receipts:
        return
    path = Path(path or "research/v20-tracking.json")
    path.parent.mkdir(parents=True,exist_ok=True)
    rows = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    active = {r["id"]:r for r in rows if announced-r["at"]<86400}
    for row in receipts:
        active.setdefault(row["id"],dict(row,at=announced))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(list(active.values()),allow_nan=False),encoding="utf-8")
    os.replace(tmp,path)


def scan(tracking_receipts=None):
    now=v.utcnow(); epoch=now.timestamp(); s=v.load_state(); z=s.setdefault('v20',{}); q=paper5(z)
    archive_excluded(s,z,epoch)
    archive_market_only(s,z,epoch)
    # Prior open positions may have been announced before selective mode.
    watched=set(z.setdefault('selective_watch',list(q['open'])))
    ctx=market_context(now); events=update_paper5(z,epoch,ctx)
    events=[e for e in events if any(e.startswith('모의 보유 V20-5% '+label(m)+' |') for m in watched)]
    watched.intersection_update(q['open'])
    events+=research_update(z,epoch,ctx)
    # Retire old independent entry engines but continue their existing positions.
    for group in (s,s.get('v18_relaxed',{})):
        if group.get('open'):
            try: v.update_positions(group,v.orderbooks(list(group['open'])),v.utcnow(),events)
            except Exception: events.append('기존 모의 보유 조회 실패')
    counts=Counter(); ranked=[]; total=0; analyzed=0; charts={}; observations={}
    for m,info in NAMES.items():
        if m in EXCLUDED_MARKETS or v.warning(info): continue
        total+=1
        try:
            time.sleep(.2); r=early(m,v.utcnow())
            if not r: charts[m]=(None,'거래봉 부족'); counts['거래봉 부족']+=1; continue
            analyzed+=1; why='스테이블코인 시장 관찰 전용' if m in MARKET_ONLY else candidate_precheck(r); charts[m]=(r,precheck(r) if m not in MARKET_ONLY else why)
            if why: counts[why]+=1; continue
            ranked.append(r)
        except Exception: charts[m]=(None,'캔들 조회 실패'); counts['캔들 조회 실패']+=1
    ranked.sort(key=lambda r:(r['ratio'],r['cash']),reverse=True)
    # Up to 40 per run; rotate remaining candidates to avoid repeatedly ignoring them.
    offset=int(z.get('simple_offset',0))%max(1,len(ranked)); selected=(ranked[offset:]+ranked[:offset])[:40]; z['simple_offset']=(offset+40)%max(1,len(ranked))
    messages=[]; compact=[]; notify_entries=[]; interest_candidates=[]; priority_markets=set(); qualified=0; opened=0; capacity_skips=0; repeat_skips=0
    z["selective_alerts"]=alert_history(z,epoch)
    if time.time()-ctx['at']>120: ctx=market_context(v.utcnow())
    condition=z.setdefault("interest_conditions",{})
    for m,(r,why) in charts.items():
        if r and candidate_precheck(r) and m in condition: condition[m]["ready"]=False
    for r in selected:
        if ctx['regime'] in ('급락','데이터 부족'): counts['시장 진입 제한']+=1; continue
        m=r['m']; lev=None
        try:
            time.sleep(.2); f=flow_sample(m,v.utcnow()); b=book(m)
            if time.time()-ctx['at']>120: ctx=market_context(v.utcnow())
            lev,why=assess_candidate(r,f,b,ctx)
            observations[m]=(f,b,None,"breakout separate") if breakout_chart(r) else (f,b,lev,why)
            state=condition.setdefault(m,{"ready":False})
            if lev and (not state.get("ready") or state.get("setup")!=lev.get("setup","simple5")):
                state.update(ready=True,episode=str(time.time()),setup=lev.get("setup","simple5"))
            elif not lev: state["ready"]=False
            interest=interest_setup(r,f,b,ctx)
            if interest:
                if lev:
                    k=(1-FEE5)/(1+FEE5)
                    interest["ceiling"]=max(lev["entry"],tick_round(min(lev["upper"],k*lev["stop"]/.975,k*(lev["t2"]+2*lev["stop"])/3),False))
                interest_candidates.append(dict(m=m,at=time.time(),stage=2 if lev else 1,levels=interest,lev=lev,episode=state.get("episode") if lev else None,score=f["buy"]+min(r["ratio"],5)/10))
            if why: counts[why]+=1; continue
            qualified+=1; text=describe(r,f,lev); messages.append(text)
            if m in q['open'] or time.time()-q['seen'].get(m,0)<3600:
                repeat_skips+=1
                status='주의 · 이미 모의 보유' if m in q['open'] else '주의 · 재진입 대기'
                compact.append(dict(new=False,text=compact_candidate(m,lev,status)))
                continue
            if len(q['open'])>=CAP5:
                capacity_skips+=1; compact.append(dict(new=False,text=compact_candidate(m,lev,'주의 · 모의 보유 한도'))); continue
            # Check fresh ask and recompute all risk/targets before hypothetical fill.
            fresh=book(m); lev2,why=assess_candidate(r,f,fresh,ctx)
            if why:
                counts['진입 직전 '+why]+=1
                compact.append(dict(new=False,text=compact_candidate(m,lev,'주의 · 진입 조건 이탈 (이전 기준가)')))
                continue
            ts=time.time(); q['open'][m]=dict(lev2,time=ts,peak=lev2['entry'],first=False,trail=False,remaining=1.,realized=0.,strategy=lev2.get('setup','simple5'),audit=entry_record(m,r,f,fresh,ctx,lev2,ts)); q['seen'][m]=ts
            # Compare the revised exit against the original with exactly the same entry.
            pair_id=m+':'+str(ts)
            pos=q['open'][m]
            pos.update(exit_policy='confirmed_v2',pair_id=pair_id)
            policy=alert_policy(z,pos["audit"],ts)
            evidence=policy if policy["status"]=="confirmed" else None
            counts["전략 판정 "+policy["status"]]+=1
            if evidence:
                # Freeze the original maximum acceptable ask for replay; do not chase.
                k=(1-FEE5)/(1+FEE5)
                ceiling=max(lev2["entry"],tick_round(min(lev2["upper"],k*lev2["stop"]/.975,k*(lev2["t2"]+2*lev2["stop"])/3),False))
                # Use the same fresh trend guard as the manual/missed-alert paths.
                # Keep paper entries and all research even if publication is blocked.
                blocked=alert_trend_reason(m,dict(lev2,upper=ceiling))
                if blocked:
                    counts["추천 직전 "+blocked]+=1
                    evidence=None
            if evidence:
                z["selective_alerts"].append(dict(m=m,at=ts,levels=dict(lev2,ceiling=ceiling),evidence=evidence,episode=state.get("episode")))
                note=compact_candidate(m,lev2,("급등 후 추가 상승 · " if lev2.get("setup")=="breakout5" else "")+"통계 기준 통과 · 모의진입")
                note+="\n유사 종료 "+str(evidence["n"])+"/"+str(evidence["cohort_n"])+"건 / 비용 가정 반영 승률 "+format(evidence["wins"]/evidence["cohort_n"],".1%")+" / 종료 평균 "+format(evidence["avg"],"+.2%")+" / 비용 가정 평균 "+format(evidence["stress_avg"],"+.2%")
                notify_entries.append(dict(new=True,text=note))
                if tracking_receipts is not None:
                    tracking_receipts.append(dict(id=pair_id,m=m,levels={
                        k:lev2[k] for k in ("entry","t1","t2","stop")}))
                priority_markets.add(m)
                watched.add(m)
            q.setdefault('exit_control_open',{})[pair_id]=dict(lev2,market=m,time=ts,peak=lev2['entry'],
                first=False,trail=False,remaining=1.,realized=0.,exit_policy='original_v1')
            status=("검증 통과 · 모의진입" if evidence else
                    "조건부 모의 후보 · 검증 중" if policy["status"]=="provisional" else "보류 · 연구 모의진입")
            opened+=1; compact.append(dict(new=True,text=compact_candidate(m,lev2,status).replace("추천 매수가:","연구 기준가:") if not evidence else compact_candidate(m,lev2,status))); events.append(f"신규 모의 {label(m)} | 진입 {fmt(lev2['entry'])}원 / 1차 {fmt(lev2['t1'])} / 2차 {fmt(lev2['t2'])} / 손절 {fmt(lev2['stop'])}원 / 현재 순수익 {net5(lev2['entry'],fresh['bid']):+.2%}")
        except Exception:
            counts['체결/호가 조회 실패']+=1
            if lev and not any(x['text'].startswith(label(m)+' |') for x in compact):
                compact.append(dict(new=False,text=compact_candidate(m,lev,'주의 · 진입 직전 확인 실패')))
    # Refresh prices before dispatching interest observations.
    fresh_interest=[]
    if time.time()-ctx["at"]>120: ctx=market_context(v.utcnow())
    for a in sorted(interest_candidates,key=lambda a:(a["stage"],a["score"]),reverse=True)[:8]:
        if a["m"] in priority_markets or time.time()-a["at"]>120: continue
        try:
            m=a["m"]; r=charts[m][0]; f=flow_sample(m,v.utcnow()); b=book(m)
            if time.time()-ctx["at"]>120: ctx=market_context(v.utcnow())
            interest=interest_setup(r,f,b,ctx)
            if not interest or b["ask"]>a["levels"]["ceiling"] or b["bid"]<=a["levels"]["stop"]: continue
            lev,_=assess_candidate(r,f,b,ctx)
            interest["ceiling"]=min(interest["ceiling"],a["levels"]["ceiling"])
            if lev:
                lev["upper"]=min(lev["upper"],interest["ceiling"])
                k=(1-FEE5)/(1+FEE5)
                interest["ceiling"]=max(lev["entry"],tick_round(min(lev["upper"],k*lev["stop"]/.975,k*(lev["t2"]+2*lev["stop"])/3),False))
            fresh_interest.append(dict(a,at=time.time(),stage=2 if lev else 1,levels=interest,lev=lev))
        except Exception: continue
    # Record observation history; only evidence-qualified entries are pushed.
    select_interest(z,fresh_interest,priority_markets,time.time())
    log=audit_state(z)
    log['scans'].append(dict(at=epoch,market_regime=ctx['regime'],market_trends=ctx.get('trends',{}),
        total=total,analyzed=analyzed,prequalified=len(ranked),selected=len(selected),qualified=qualified,
        opened=opened,capacity_skips=capacity_skips,repeat_skips=repeat_skips,rejections=dict(counts)))
    # Keep recent scan diagnostics for 30 days, and all detailed completed trade records.
    log['scans']=[x for x in log['scans'] if epoch-x['at']<=30*86400]
    z['latest']=messages[:10]; z['latest_time']=v.utcnow().isoformat(); z['market_context']=ctx
    z['latest_compact']=compact; z['selective_watch']=sorted(watched); v.save(s)
    # Preserve live paper state even if independent research fails.
    try:
        rs,quotes=research.start(v,charts,time.time(),ctx)
        research.advance(rs,quotes,time.time())
        research.post_stop_research(log['trades'],quotes,time.time())
        research.sample(rs,quotes,charts,observations,ctx,v,flow_sample,assess,usable_flow)
        research.save(rs)
        print('Research active:',len(rs['active']))
    except Exception as exc:
        print('Research collection failed:',type(exc).__name__,str(exc)[:160])
    return compact_notification(ctx,notify_entries,events)

def pc_online():
    """Fail open: never suppress reports if health cannot be verified."""
    import json, requests
    token=os.getenv("PC_STATUS_TOKEN","").strip()
    if not token: return False
    try:
        r=requests.get("https://api.github.com/repos/Kking-a/upbit-pc-research/contents/pc_health.json",
            headers={"Authorization":"Bearer "+token,"Accept":"application/vnd.github.raw+json"},
            params={"ref":"main"},timeout=8,allow_redirects=False)
        if r.status_code!=200: return False
        d=r.json()
        return d.get("version")==1 and type(d.get("at")) is int and 0<=time.time()-d["at"]<=720
    except Exception:
        return False

def skip_idle_report(text, online):
    # Preserve all candidate, market risk, position, error and command messages.
    return online and text=="V20 간결 알림 (모의)\n\n신규 추천 종목 없음\n\n목표가 미검증 · 실제 주문 없음"

def main():
    if not os.getenv('TELEGRAM_BOT_TOKEN') or not os.getenv('TELEGRAM_CHAT_ID'): raise SystemExit('텔레그램 환경변수 누락')
    NAMES.update({a['market']:a for a in v.api('market/all',is_details='true') if a['market'].startswith('KRW-')}); v.telegram=telegram
    old_report=old.report; old_analysis=old.analysis; old_missed=old.missed_alerts
    old.missed_alerts=missed_alerts
    old.report=lambda s: old_report(s)+'\n'+summary(s.get('v20',{}))+'\n상세 분석 기록 '+str(len(s.get('v20',{}).get('analysis_log',{}).get('trades',[])))+'건'
    def analysis(symbol,cost=None):
        if symbol.upper() in EXCLUDED_NAMES: return '사용자 지정 제외 종목: 분석 및 추천 제외'
        matches=[m for m,a in NAMES.items() if a.get('korean_name')==symbol or m[4:]==symbol.upper()]
        if len(matches)!=1: return '종목명 또는 코드를 확인하세요.'
        m=matches[0]
        if m in EXCLUDED_MARKETS: return '사용자 지정 제외 종목: 분석 및 추천 제외'
        if m in MARKET_ONLY:
            try:
                b=book(m)
                return label(m)+' | 현재 매도호가 '+fmt(b['ask'])+'원 / 시장 관찰 전용 (스테이블코인 · 매매 후보 제외)'
            except Exception: return label(m)+' | 시장 관찰 전용 / 최신 호가 확인 불가'
        if v.warning(NAMES[m]): return '유의 종목: 신규 분석 제외'
        try:
            r=early(m,v.utcnow()); f=flow_sample(m,v.utcnow()); b=book(m); ctx=market_context(v.utcnow())
            text=f'{label(m)} | 현재 매도호가 {fmt(b["ask"])}원 / 매수호가 {fmt(b["bid"])}원\n시장: {ctx["regime"]}'
            if cost is not None and float(cost)>0: text+=f'\n입력 매수단가 대비 순수익 추정 {net5(float(cost),b["bid"]):+.2%}'
            if not r: return text+'\n거래봉 부족'
            why=candidate_precheck(r); lev,reason=assess_candidate(r,f,b,ctx)
            if not why and lev:
                blocked=alert_trend_reason(m,lev)
                if blocked: return text+'\n진입 보류: '+blocked
                policy=alert_policy(v.load_state().get("v20",{}),entry_record(m,r,f,b,ctx,lev,time.time()),time.time())
                if policy["status"]=="hold":
                    return text+'\n진입 보류: '+policy["reason"]
                if policy["status"]=="provisional":
                    return text+'\n조건부 모의 추천 · 검증 중 (실제 진입 보류)\n'+describe(r,f,lev).replace("추천 매수가:","조건부 모의 진입가:")
                return text+'\n'+describe(r,f,lev)
            return text+'\n진입 보류: '+str(why or reason)
        except Exception: return f'{label(m)} | 데이터 조회 실패'
    old.analysis=analysis
    def command_sender(text):
        if str(text).startswith('최근 관찰 후보'):
            z=v.load_state().get('v20',{})
            items=z.get('latest_compact')
            candidates=([x['text'] for x in items if x['new']]+[x['text'] for x in items if not x['new']]) if items is not None else z.get('latest',[])
            candidates=[x for x in candidates if not excluded_text(x) and not market_only_text(x)]
            # A stored candidate is not a current recommendation. Do not replay old entry ranges.
            text='최근 모의 연구 기록 (저장 시점 '+z.get('latest_time','없음')+')\n'
            text+=('\n'.join(dict.fromkeys(x.splitlines()[0].split(' | ',1)[0]+' | 과거 관찰 · 현재 진입 미확인' for x in candidates[:10])) or '후보 없음')
            text+='\n현재 진입 여부는 /분석 종목명으로 최신 추세 재확인 · 실제 주문 없음'
        telegram(text)
    v.telegram=command_sender
    try: old.commands()
    finally: v.telegram=telegram; old.report=old_report; old.analysis=old_analysis; old.missed_alerts=old_missed
    # The PC notifier owns automatic grades, cooldowns, hourly digests and price alerts.
    # Explicit Telegram commands above continue to work independently.
    scan()

if __name__=='__main__': main()
