"""Paper-only, shadow entry timing research. No order, network, or alert calls.

All prices must be observed, and bars must be actual completed 1-minute bars.
Call evaluate() repeatedly on each existing candidate using contemporaneous data.
READY is a research label, not an instruction to trade.
"""
from dataclasses import dataclass
from math import isfinite, ceil

@dataclass(frozen=True)
class Bar:
    start: float  # UTC epoch seconds, start of 1m interval
    high: float
    low: float
    close: float

@dataclass(frozen=True)
class Config:
    fee_per_side: float = .0005
    max_quote_age: float = 15
    max_trade_age: float = 15
    watch_seconds: float = 900
    max_spread: float = .002
    max_entry_cost: float = .0035
    min_pullback: float = .002
    max_above_low: float = .008
    min_buy_share: float = .55
    min_reward_risk: float = 1.5

@dataclass(frozen=True)
class Decision:
    state: str  # WATCH, READY, REJECT, DATA_MISSING
    reason: str
    immediate_net: float | None = None
    entry_ask: float | None = None
    support: float | None = None

def evaluate(*, now, signal_at, signal_price, lower, upper, stop, target,
             bid, ask, quote_at, buy_share, trade_at, trades, bars,
             config=Config()):
    """No mutation; caller logs same signal ID and compares against baseline."""
    v=(now,signal_at,signal_price,lower,upper,stop,target,bid,ask,quote_at,
       buy_share,trade_at,trades)
    if not all(isinstance(x,(int,float)) and isfinite(x) for x in v):
        return Decision("DATA_MISSING","invalid_fields")
    if not (0<stop<lower<=upper<target and signal_price>0 and 0<bid<=ask
            and 0<=buy_share<=1 and trades>=0 and 0<=config.fee_per_side<.01):
        return Decision("DATA_MISSING","invalid_levels_or_quote")
    if now<signal_at:
        return Decision("DATA_MISSING","future_signal")
    if now-signal_at>config.watch_seconds:
        return Decision("REJECT","expired")
    if not (0<=now-quote_at<=config.max_quote_age and
            0<=now-trade_at<=config.max_trade_age and trades>=10):
        return Decision("DATA_MISSING","stale_or_sparse_quote_trade")
    f=config.fee_per_side
    net=lambda p: p*(1-f)/(ask*(1+f))-1
    immediate=net(bid)
    def result(state,reason,support=None):
        return Decision(state,reason,immediate,ask,support)
    if bid<=stop:
        return result("REJECT","stop_already_broken")
    if ask>upper:
        return result("WATCH","above_entry_range")
    if ask<lower:
        return result("WATCH","below_entry_range")
    if ((ask-bid)/((ask+bid)/2)>config.max_spread or
            immediate < -config.max_entry_cost):
        return result("WATCH","spread_or_cost")
    valid=[]
    for b in sorted(bars,key=lambda b:b.start):
        if not all(isfinite(x) for x in (b.start,b.high,b.low,b.close)):
            return result("DATA_MISSING","invalid_bar")
        if b.start % 60 or not 0<b.low<=b.close<=b.high:
            return result("DATA_MISSING","invalid_bar")
        if b.start+60<=now and b.start>=signal_at:
            valid.append(b)
    # Require three real consecutive bars fully after detection. No synthetic candles.
    if len(valid)<3:
        return result("WATCH","await_completed_bars")
    if valid[0].start != ceil(signal_at/60)*60 or len({b.start for b in valid}) != len(valid) or any(
        b.start-a.start!=60 for a,b in zip(valid,valid[1:])):
        return result("DATA_MISSING","missing_or_duplicate_bars")
    if now-(valid[-1].start+60)>=60:
        return result("DATA_MISSING","stale_bars")
    trough=min(range(len(valid)),key=lambda i:valid[i].low)
    support=valid[trough].low
    # A low alone is not enough: require two subsequent, completed higher/equal lows
    # and increasing closes. A further lower low returns to WATCH on next call.
    if len(valid)-trough<3:
        return result("WATCH","await_support_retest",support)
    peak=max([signal_price]+[b.high for b in valid[:trough]])
    if 1-support/peak<config.min_pullback:
        return result("WATCH","no_pullback",support)
    a,b=valid[-2:]
    if not (a.low>=support and b.low>=a.low and b.close>a.close and
            bid>=support and ask>=b.close):
        return result("WATCH","support_not_confirmed",support)
    if ask/support-1>config.max_above_low:
        return result("WATCH","chase_distance",support)
    if buy_share<config.min_buy_share:
        return result("WATCH","weak_buy_flow",support)
    risk=-net(stop)
    if risk<=0 or net(target)/risk<config.min_reward_risk:
        return result("WATCH","insufficient_net_reward",support)
    return result("READY","pullback_recovery_confirmed",support)

@dataclass(frozen=True)
class EarlyConfig(Config):
    """Exploratory low-base accumulation thresholds; not a production rule."""
    lookback_bars: int = 12
    max_base_range: float = .025
    max_base_low_distance: float = .006
    max_last3_low_drop: float = .003
    min_buy_share: float = .60
    min_previous_buy_share: float = .53
    min_relative_volume: float = 1.25

def evaluate_early(*, now, signal_at, signal_price, lower, upper, stop,
                   target, bid, ask, quote_at, buy_share, previous_buy_share,
                   relative_volume, obv_change, trade_at, trades, bars,
                   config=EarlyConfig()):
    """Immediate shadow recommendation if accumulation is detected near a low.

    Inputs are causally available on the current scan: actual completed 1m bars,
    observed quotes, buy notional shares over two preceding disjoint windows,
    comparable relative volume and signed OBV change. No post-signal wait.
    Log alongside the unchanged detector and delayed-confirmation comparator.
    """
    v=(now,signal_at,signal_price,lower,upper,stop,target,bid,ask,quote_at,
       buy_share,previous_buy_share,relative_volume,obv_change,trade_at,trades)
    if not all(isinstance(x,(int,float)) and isfinite(x) for x in v):
        return Decision("DATA_MISSING","invalid_fields")
    if not (0<stop<lower<=upper<target and signal_price>0 and 0<bid<=ask
            and 0<=buy_share<=1 and 0<=previous_buy_share<=1
            and relative_volume>=0 and trades>=0 and 0<=config.fee_per_side<.01):
        return Decision("DATA_MISSING","invalid_levels_or_quote")
    if now<signal_at:
        return Decision("DATA_MISSING","future_signal")
    if now-signal_at>config.watch_seconds:
        return Decision("REJECT","expired")
    if not (0<=now-quote_at<=config.max_quote_age and
            0<=now-trade_at<=config.max_trade_age and trades>=10):
        return Decision("DATA_MISSING","stale_or_sparse_quote_trade")
    f=config.fee_per_side
    net=lambda p:p*(1-f)/(ask*(1+f))-1
    immediate=net(bid)
    def result(state,reason,support=None):
        return Decision(state,reason,immediate,ask,support)
    if bid<=stop:
        return result("REJECT","stop_already_broken")
    if not lower<=ask<=upper:
        return result("WATCH","outside_entry_range")
    if (ask-bid)/((ask+bid)/2)>config.max_spread or immediate < -config.max_entry_cost:
        return result("WATCH","spread_or_cost")
    end=int(now//60)*60
    start=end-config.lookback_bars*60
    valid=sorted((b for b in bars if start<=b.start<end),key=lambda b:b.start)
    if [b.start for b in valid]!=list(range(start,end,60)):
        return result("DATA_MISSING","missing_or_duplicate_bars")
    if not all(isfinite(x) for b in valid for x in (b.high,b.low,b.close)) or not all(
            0<b.low<=b.close<=b.high for b in valid):
        return result("DATA_MISSING","invalid_bar")
    support=min(b.low for b in valid)
    high=max(b.high for b in valid)
    if high/support-1>config.max_base_range:
        return result("WATCH","not_low_base",support)
    prior_low=min(b.low for b in valid[-6:-3])
    recent_low=min(b.low for b in valid[-3:])
    if recent_low<prior_low*(1-config.max_last3_low_drop):
        return result("WATCH","low_still_falling",support)
    if bid<support or ask/support-1>config.max_base_low_distance:
        return result("WATCH","not_near_observed_low",support)
    if (buy_share<config.min_buy_share or previous_buy_share<config.min_previous_buy_share
            or relative_volume<config.min_relative_volume or obv_change<=0):
        return result("WATCH","accumulation_evidence_insufficient",support)
    risk=-net(stop)
    if risk<=0 or net(target)/risk<config.min_reward_risk:
        return result("WATCH","insufficient_net_reward",support)
    return result("READY","immediate_low_base_accumulation",support)
