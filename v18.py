"""V18 research extension. Keep scanner.py and v17_state.json intact.
Run with python v18.py instead of python scanner.py. No live orders.
"""
import os, re, math
from collections import Counter
import scanner as v

CAPTURE = {}
CHART = {}
ORIG_SETUP, ORIG_FLOW = v.setup, v.flow


def candles(m, end, days=0):
    d = ORIGINAL_CANDLES(m, end, days)
    CHART[id(d)] = (m,end)
    return d


ORIGINAL_CANDLES = v.candles


def capture_setup(d, btc):
    checks, gate, base = ORIG_SETUP(d, btc)
    m,end = CHART.get(id(d),(None,None))
    if m and len(d) and d.index[-1] == end-v.pd.Timedelta(hours=1) and bool(d.iloc[-1].valid):
        CAPTURE[m] = {'x':d.iloc[-1], 'ch':checks.iloc[-1], 'base':bool(base.iloc[-1]), 'strict':bool(gate.iloc[-1]), 'end':end}
    return checks, gate, base


def capture_flow(m,b):
    f = ORIG_FLOW(m,b)
    if m in CAPTURE: CAPTURE[m].update(f=f,b=b,at=v.utcnow())
    return f


def assess(r):
    x,ch,f = r['x'],r['ch'],r['f']
    lo,hi=v.levels(x); entry=v.buy_vwap(r['b'],v.NOTIONAL)
    lev=v.exit_levels(entry,float(x.atr),float(x.low48))
    reasons=[]
    if not r['base']: reasons.append('시장/유동성/변동성')
    if not (ch['저점권'] and (ch['반등'] or ch['RSI회복']) and ch.sum()>=5): reasons.append('차트 회복 조건')
    if f['buy']<.55: reasons.append('매수세 55% 미달')
    if f['large']<.50: reasons.append('대형 매수 50% 미달')
    if f['imb']<.50: reasons.append('호가 매수잔량 부족')
    if f['spread']>.004 or f['depth']<v.NOTIONAL*3: reasons.append('스프레드/유동성')
    if not lo<=f['ask']<=hi or not lo<=entry<=hi: reasons.append('진입범위 이탈')
    if not lev: reasons.append('손절폭 부적합')
    if not -2000<=v.time.time()*1000-r['b']['timestamp']<=15000 or r['at'].floor('h')!=r['end'] or r['end']!=v.utcnow().floor('h'): reasons.append('신호/호가 만료')
    return reasons,lo,hi,entry,lev


def describe(m,r,a):
    reasons,lo,hi,entry,lev=a; f=r['f']; ch=r['ch']
    mood='매집/흡수 의심' if ch['저점권'] and ch['OBV유입'] and f['buy']>=.55 else '매도압력 의심' if f['buy']<.40 else '관찰'
    out=f'{m} | {mood} | 차트 {int(ch.sum())}/9\n매수 {f["buy"]:.1%} / 대형 {f["large"]:.1%} / 호가 {f["imb"]:.1%} / 스프레드 {f["spread"]:.2%}\n매도호가 {v.fmt(f["ask"])}원 | 체결 {f["n"]}건\n가상 진입 {v.fmt(lo)}~{v.fmt(hi)}원 / 추격 금지 {v.fmt(hi)}원 초과\n'
    if lev: out+=f'가상 기준 {v.fmt(entry)} / 목표1 {v.fmt(lev[1])} / 목표2 {v.fmt(lev[2])} / 손절 {v.fmt(lev[0])}\n'
    return out+('대기: '+', '.join(reasons) if reasons else '완화형 조건 충족 (모의 전용)')+'\n유효: 다음 정시 전, 호가는 즉시 재확인. 급등 확률 검증 부족.'


def cohort(s):
    return s.setdefault('v18_relaxed',{'open':{},'closed':[],'seen':{},'watch':{},'scans':0})


def report(s):
    q=cohort(s)
    return '\n'.join('['+name+']\n'+'\n'.join(v.paper_report(st)) for name,st in [('기존 V17',s),('V18 완화형',q)])


def run_scan():
    CAPTURE.clear(); CHART.clear()
    v.candles,v.setup,v.flow=candles,capture_setup,capture_flow
    try: original=v.scan()
    finally: v.candles,v.setup,v.flow=ORIGINAL_CANDLES,ORIG_SETUP,ORIG_FLOW
    s=v.load_state(); q=cohort(s); lines=[]
    v.update_positions(q,v.orderbooks(list(q['open'])),v.utcnow(),lines)
    ranked=[]; counts=Counter(); opened=[]
    # Refresh snapshots before any simulated entry; do not use stale scan books.
    for m,r in CAPTURE.items():
        if 'f' not in r or m in v.EXCLUDED_MARKETS|v.STABLE: continue
        try:
            if not -2000<=v.time.time()*1000-r['b']['timestamp']<=15000:
                r['b']=v.orderbooks([m]).get(m); r['f']=ORIG_FLOW(m,r['b']); r['at']=v.utcnow()
            a=assess(r); reasons,lo,hi,entry,lev=a
            counts.update(reasons)
            end=r['at'].floor('h').isoformat()
            if not reasons and m not in q['open'] and q['seen'].get(m)!=end:
                stop,t1,t2=lev; ts=r['at'].isoformat()
                q['open'][m]=dict(market=m,time=ts,last=ts,entry=entry,qty=v.NOTIONAL/entry,stop=stop,t1=t1,t2=t2,first=None,gap=False)
                q['seen'][m]=end; opened.append(m)
            ranked.append((len(reasons),-int(r['ch'].sum()),-r['f']['buy'],m,describe(m,r,a)))
        except RuntimeError: raise
        except Exception: counts['추가 수급/호가 표본 부족']+=1
    ranked.sort(); q['scans']+=1
    q['latest']=[x[-1] for x in ranked[:3]]; q['latest_time']=v.utcnow().isoformat(); v.save(s)
    summary='V18 병행 모의 연구 | 완화형 신규 '+str(len(opened))+'건 '+', '.join(opened)
    summary+='\n탈락 집계(중복 가능): '+(', '.join(f'{k} {n}건' for k,n in counts.most_common()) or '없음')
    summary+='\n'+ '\n'.join(lines+v.paper_report(q)[:3])
    summary+='\n\n관찰 상위 3개 (매수 추천 아님)\n'+ ('\n\n'.join(q['latest']) or '유효 수급 표본 없음')
    v.telegram(original+'\n\n'+summary)


def analysis(symbol, cost=None):
    if not re.fullmatch(r'[A-Z0-9]{1,20}',symbol): return '종목 코드를 확인하세요.'
    m='KRW-'+symbol; markets={x['market']:x for x in v.api('market/all',is_details='true')}
    if m not in markets: return '업비트 원화 마켓에 없는 종목: '+symbol
    end=v.utcnow().floor('h'); btc=ORIGINAL_CANDLES('KRW-BTC',end); d=ORIGINAL_CANDLES(m,end)
    ch,gate,base=ORIG_SETUP(d,btc); x=d.iloc[-1]
    tick=v.api('ticker',markets=m)[0]; px=float(tick['trade_price'])
    head=f'{markets[m]["korean_name"]} ({m}) | 현재가 {v.fmt(px)}원'
    if cost is not None: head+=f'\n입력 평단 {v.fmt(cost)}원 / 평가손익 {(px/cost-1):+.2%} (비용 제외)'
    if v.warning(markets[m]): return head+'\n유의/경보 종목: 진입 분석 제외.'
    if d.index[-1]!=end-v.pd.Timedelta(hours=1) or not bool(x.valid): return head+'\n연속 봉 부족: 신호 산출 보류.'
    try:
        b=v.orderbooks([m]).get(m); f=ORIG_FLOW(m,b); r=dict(x=x,ch=ch.iloc[-1],base=bool(base.iloc[-1]),f=f,b=b,at=v.utcnow(),end=end)
        return head+'\n'+describe(m,r,assess(r))+'\n24~48시간 예측 확률: 검증 부족.'
    except ValueError: return head+'\n호가/체결 표본 부족: 수급 판단 보류.'


def missed_alerts(s):
    return "놓친 알림 조회는 V20 실행에서 지원합니다."


def commands():
    token=os.environ['TELEGRAM_BOT_TOKEN']; owner=os.environ['TELEGRAM_CHAT_ID'].strip()
    s=v.load_state(); offset=s.get('v18_update_offset',0)
    try:
        response=v.requests.post(f'https://api.telegram.org/bot{token}/getUpdates',json={'offset':offset,'limit':20,'timeout':0,'allowed_updates':['message']},timeout=12)
        response.raise_for_status(); payload=response.json()
        if not payload.get('ok'): raise ValueError()
    except Exception: print('텔레그램 명령 조회 실패 (인증정보 비공개)'); return
    for u in payload['result']:
        msg=u.get('message',{}); text=msg.get('text','').strip().split(); s['v18_update_offset']=u['update_id']+1
        if str(msg.get('chat',{}).get('id'))!=owner or msg.get('chat',{}).get('type')!='private' or not text or not text[0].startswith('/'):
            v.save(s); continue
        try:
            cmd=text[0].split('@')[0]; q=cohort(s)
            if cmd=='/내아이디' and len(text)==1: answer='Chat ID: '+owner
            elif cmd=='/분석' and len(text)==2: answer=analysis(text[1].upper())
            elif cmd=='/보유' and len(text)==3:
                cost=float(text[2].replace(',',''))
                if not math.isfinite(cost) or cost<=0: raise ValueError()
                answer=analysis(text[1].upper(),cost)
            elif cmd=='/추천': answer='최근 관찰 후보 (추천 아님) | '+q.get('latest_time','기록 없음')+'\n'+'\n\n'.join(q.get('latest',[]))
            elif cmd=='/놓친알림' and len(text)==1: answer=missed_alerts(s)
            elif cmd=='/수익률': answer=report(s)
            elif cmd=='/시장':
                t=v.api('ticker',markets='KRW-BTC')[0]; answer=f'BTC {v.fmt(t["trade_price"])}원 / 전일 대비 {t["signed_change_rate"]:+.2%}\n시장 전체 방향 예측 아님.'
            else: answer='/분석 FOLD | /보유 STX 429 | /추천 | /놓친알림 | /수익률 | /시장\n다음 탐색 실행 시 처리, 즉시 응답 아님.'
        except Exception: answer='명령 처리 실패: 종목/입력값 또는 API 상태 확인. 인증정보 비공개.'
        v.telegram(answer); v.save(s)


if __name__=='__main__':
    if not os.getenv('TELEGRAM_BOT_TOKEN') or not os.getenv('TELEGRAM_CHAT_ID'): raise SystemExit('텔레그램 환경변수 누락')
    run_scan(); commands()
