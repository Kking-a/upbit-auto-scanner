"""Paper-only indicator math. No network, orders or alert policy."""
import math
import statistics as st

VERSION="indicator-research-v1"
FIELDS=("atr_pct","bb_width","bb_width_ratio","rvol","cvd_ratio","cvd_price_move",
        "ofi_norm","profile_poc_distance","relative_strength")
LABELS=("ind_low_atr","ind_squeeze","ind_rvol","ind_cvd_divergence",
        "ind_ofi_positive","ind_profile_near","ind_relative_strength","ind_combined")

def number(v):
    return type(v) in (int,float) and math.isfinite(v)

def candle_features(closes, highs, lows, volumes):
    """Completed equally spaced bars; ATR14 simple mean, BB20 +/- 2 std."""
    if len(closes)<21 or not (len(closes)==len(highs)==len(lows)==len(volumes)):
        return {}
    if not all(number(x) and x>0 for x in closes+highs+lows) or not all(number(x) and x>=0 for x in volumes):
        return {}
    tr=[max(highs[i]-lows[i],abs(highs[i]-closes[i-1]),abs(lows[i]-closes[i-1])) for i in range(1,len(closes))]
    out={"atr_pct":st.mean(tr[-14:])/closes[-1]}
    def width(a): return 4*st.pstdev(a)/st.mean(a)
    out["bb_width"]=width(closes[-20:])
    if len(closes)>=40:
        earlier=width(closes[-40:-20])
        if earlier>0: out["bb_width_ratio"]=out["bb_width"]/earlier
    base=st.mean(volumes[-21:-1])
    if base>0: out["rvol"]=volumes[-1]/base
    return out

def sampled_ofi(previous,current):
    """Best-quote snapshot OFI, not event-by-event OFI. Sizes in coin units."""
    keys=("bid","ask","bid_size","ask_size")
    if not all(number(q.get(k)) and q[k]>0 for q in (previous,current) for k in keys):
        return None
    p,c=previous,current
    if p["bid"]>p["ask"] or c["bid"]>c["ask"]: return None
    raw=(c["bid_size"]*(c["bid"]>=p["bid"])-p["bid_size"]*(c["bid"]<=p["bid"])
         -c["ask_size"]*(c["ask"]<=p["ask"])+p["ask_size"]*(c["ask"]>=p["ask"]))
    return raw/sum(q[k] for q in (p,c) for k in ("bid_size","ask_size"))

def price_bin(price):
    # Approximate trade-volume profile using fixed log-price bins (~0.5%).
    return math.floor(math.log(price)/math.log(1.005))

def profile_distance(bins,price):
    if not bins or not number(price) or price<=0:return None
    good={int(k):v for k,v in bins.items() if number(v) and v>0}
    if not good:return None
    k=max(good,key=lambda k:(good[k],-k))
    return price/(1.005**(k+.5))-1

def flags(x):
    checks={"ind_low_atr":("atr_pct",lambda v:v<=.015),
        "ind_squeeze":("bb_width_ratio",lambda v:v<=.65),
        "ind_rvol":("rvol",lambda v:v>=1.5),
        "ind_ofi_positive":("ofi_norm",lambda v:v>=.10),
        "ind_profile_near":("profile_poc_distance",lambda v:0<=v<=.015),
        "ind_relative_strength":("relative_strength",lambda v:v>=.005)}
    out={k:(fn(x[f]) if number(x.get(f)) else None) for k,(f,fn) in checks.items()}
    out["ind_cvd_divergence"]=(x["cvd_ratio"]>=.2 and -.01<=x["cvd_price_move"]<=.003
        if number(x.get("cvd_ratio")) and number(x.get("cvd_price_move")) else None)
    # Fixed prospective candidate, not optimized; unknown is not negative.
    combo=[out[k] for k in ("ind_cvd_divergence","ind_rvol","ind_relative_strength")]
    out["ind_combined"]=all(combo) if None not in combo else None
    return out

def selftest():
    p=[100.0]*40
    v=[1.0]*39+[2.0]
    f=candle_features(p,[101.0]*40,[99.0]*40,v)
    assert abs(f["atr_pct"]-.02)<1e-9 and f["bb_width"]==0 and f["rvol"]==2
    assert "bb_width_ratio" not in f
    q=dict(bid=100,ask=101,bid_size=10,ask_size=10)
    assert sampled_ofi(q,dict(q,bid_size=20,ask_size=5))>0
    assert sampled_ofi(q,dict(q,ask_size=30))<0
    assert sampled_ofi(q,{}) is None
    assert abs(profile_distance({price_bin(100):10},100))<.005
    assert flags({})["ind_combined"] is None
    assert flags(dict(cvd_ratio=.3,cvd_price_move=0,rvol=2,relative_strength=.01))["ind_combined"]
    print("Indicator research self-test OK")

if __name__=="__main__": selftest()
