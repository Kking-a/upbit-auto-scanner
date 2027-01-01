import unittest
from pc_entry_confirmation import Bar,evaluate_early

def setup(**kw):
    now=720
    bars=[Bar(t,100.3,99.95,100.03) for t in range(0,now,60)]
    a=dict(now=now,signal_at=now,signal_price=100.05,lower=100.00,upper=100.40,
           stop=99.0,target=103.0,bid=100.05,ask=100.10,quote_at=718,
           buy_share=.64,previous_buy_share=.56,relative_volume=1.5,obv_change=.15,
           trade_at=718,trades=40,bars=bars)
    a.update(kw)
    return a
class Tests(unittest.TestCase):
    def check(self,state,reason,**kw):
        v=evaluate_early(**setup(**kw))
        self.assertEqual((v.state,v.reason),(state,reason))
    def test_immediate_at_detection(self):
        self.check("READY","immediate_low_base_accumulation")
    def test_no_waiting_for_future_bar(self):
        a=setup()["bars"]+[Bar(720,200,1,80)]
        self.check("READY","immediate_low_base_accumulation",bars=a)
    def test_decreasing_low(self):
        a=setup()["bars"];a[-1]=Bar(660,100.05,99.5,99.7)
        self.check("WATCH","low_still_falling",bars=a)
    def test_weak_previous_buy(self):
        self.check("WATCH","accumulation_evidence_insufficient",previous_buy_share=.49)
    def test_weak_obv(self):
        self.check("WATCH","accumulation_evidence_insufficient",obv_change=-.1)
    def test_no_volume(self):
        self.check("WATCH","accumulation_evidence_insufficient",relative_volume=1.0)
    def test_missing_data(self):
        self.check("DATA_MISSING","missing_or_duplicate_bars",bars=setup()["bars"][1:])
    def test_cost(self):
        self.check("WATCH","spread_or_cost",bid=99.85)
    def test_away_from_low(self):
        a=setup()["bars"];a[0]=Bar(0,100.3,99.1,100.05)
        self.check("WATCH","not_near_observed_low",bars=a)
    def test_stale(self):
        self.check("DATA_MISSING","stale_or_sparse_quote_trade",trade_at=690)
if __name__=="__main__":unittest.main()
