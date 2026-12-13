"""Prospective visible-depth research only; no exchange orders."""
import math
from statistics import median

LABEL = "thin_ask_prebreakout_v1"
PAPER_SIZE = 500_000  # KRW model size, not a position-size recommendation.


def number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def depth_cost(units):
    """Visible notional inside bands from best ask/bid; unknown if book ends early."""
    result = {}
    for side, bands in (("ask", (1, 3, 5)), ("bid", (1,))):
        for pct in bands:
            key = f"{side}_cost_{pct}pct"
            result[key] = None
            try:
                levels = [(float(u[side+"_price"]), float(u[side+"_size"])) for u in units]
                if not levels or any(not number(p) or not number(v) or p <= 0 or v < 0 for p,v in levels):
                    continue
                prices = [p for p,_ in levels]
                if any((b <= a if side == "ask" else b >= a) for a,b in zip(prices,prices[1:])):
                    continue
                bound = prices[0]*(1+pct/100 if side == "ask" else 1-pct/100)
                if (prices[-1] < bound if side == "ask" else prices[-1] > bound):
                    continue
                result[key] = sum(p*v for p,v in levels if (p <= bound if side == "ask" else p >= bound))
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
    return result


def early_candidate(recent, older, prior):
    """A separate prospective hypothesis, never infer hidden liquidity or wall ownership."""
    if len(recent) < 5 or len(older) < 5 or len(prior) < 24:
        return None
    sequence = sorted(older+recent, key=lambda x:x['at'])
    if any(not 0 < b['at']-a['at'] <= 15 for a,b in zip(sequence,sequence[1:])):
        return None
    q = recent[-1]
    lookback = sorted(prior+[q], key=lambda x:x['at'])
    if lookback[-1]['at']-lookback[0]['at'] < 240 or any(not 0 < b['at']-a['at'] <= 15 for a,b in zip(lookback,lookback[1:])):
        return None
    low = min(x["bid"] for x in lookback)
    move = q['mid']/recent[0]['mid']-1
    if not (0 < low < q["bid"] <= q['ask'] and q['ask']/low <= 1.015 and -.002 <= move <= .012 and 0 <= q['spread'] <= .003):
        return None
    if q['mid']/lookback[0]['mid'] < .99 or max(x['mid'] for x in recent)/min(x['mid'] for x in recent) > 1.02:
        return None
    cash = sum(x['cash'] for x in recent); old_cash = sum(x['cash'] for x in older)
    buy_cash = sum(x['buy_cash'] for x in recent)
    if cash < PAPER_SIZE or old_cash/len(older) > 500_000 or sum(x['n'] for x in recent)<10:
        return None
    if old_cash and cash/len(recent) < 2*old_cash/len(older):
        return None
    if buy_cash/cash < .65:
        return None
    ask = q.get('ask_cost_1pct'); bid = q.get('bid_cost_1pct')
    old_asks = [x.get('ask_cost_1pct') for x in older]
    old_bids = [x.get('bid_cost_1pct') for x in older]
    new_asks = [x.get('ask_cost_1pct') for x in recent]
    if not all(number(x) and x>0 for x in [ask,bid,*old_asks,*old_bids,*new_asks]):
        return None
    if not (number(q.get('ask_size')) and number(q.get('bid_size')) and q['ask']*q['ask_size'] >= PAPER_SIZE and q['bid']*q['bid_size'] >= PAPER_SIZE):
        return None
    if not (PAPER_SIZE <= ask <= 2*buy_cash and median(new_asks) <= .8*median(old_asks)
            and ask <= .8*median(old_asks) and bid >= max(2*PAPER_SIZE, .8*median(old_bids), ask)):
        return None
    return {'low':low,'move':move,'buy':buy_cash/cash,'buy_cash':buy_cash,'old_cash':old_cash,
            'cash':cash,'ask_cost_1pct':ask,'ask_cost_3pct':q.get('ask_cost_3pct'),
            'ask_cost_5pct':q.get('ask_cost_5pct'),'bid_cost_1pct':bid,'old_ask_median':median(old_asks),
            'old_bid_median':median(old_bids)}


def fresh_depth_ok(units, features, buy_cash):
    if not units or min(float(units[0]['ask_price'])*float(units[0]['ask_size']), float(units[0]['bid_price'])*float(units[0]['bid_size'])) < PAPER_SIZE:
        return False
    costs = depth_cost(units)
    ask,bid=costs['ask_cost_1pct'],costs['bid_cost_1pct']
    return (number(ask) and number(bid) and PAPER_SIZE <= ask <= min(2*buy_cash, 1.2*features['ask_cost_1pct'], .8*features['old_ask_median'])
            and bid >= max(2*PAPER_SIZE, .8*features['old_bid_median'], ask))


def selftest():
    book=[dict(ask_price=100+i,ask_size=5000 if i==0 else 1000,bid_price=99-i,bid_size=20000) for i in range(7)]
    c=depth_cost(book)
    assert c['ask_cost_1pct']==601000 and c['ask_cost_3pct']==806000
    assert depth_cost(book[:1])['ask_cost_1pct'] is None
    seq=[dict(at=i*10,mid=100,ask=100.1,bid=99.9,spread=.002,cash=0,buy_cash=0,n=0,
              ask_cost_1pct=1_000_000,bid_cost_1pct=2_000_000,ask_size=6000,bid_size=6000) for i in range(30)]
    for x in seq[-6:]: x.update(mid=100,ask=100.1,bid=99.9,cash=200000,buy_cash=160000,n=4,ask_cost_1pct=600000)
    seq[0].update(mid=99.8,bid=99.7,ask=99.9)
    f=early_candidate(seq[-6:],seq[-12:-6],seq[:-1])
    assert f and f['buy']==.8
    assert fresh_depth_ok(book,f,960000)
    assert not fresh_depth_ok(book[:1],f,960000)
    bad=[dict(x,buy_cash=0) for x in seq[-6:]]
    assert early_candidate(bad,seq[-12:-6],seq[:-1]) is None
    bad=[dict(x,bid_cost_1pct=100000) for x in seq[-6:]]
    assert early_candidate(bad,seq[-12:-6],seq[:-1]) is None
    bad=[dict(x,ask_cost_1pct=1_500_000) for x in seq[-6:]]
    assert early_candidate(bad,seq[-12:-6],seq[:-1]) is None
    print('Thin book research self-test OK')

if __name__=='__main__': selftest()
