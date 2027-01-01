import unittest
from pc_entry_confirmation import Bar, evaluate

def inputs(**kw):
    a=dict(now=240,signal_at=0,signal_price=100.5,lower=99.8,upper=100.6,
           stop=99.0,target=103.5,bid=100.10,ask=100.20,quote_at=235,
           buy_share=.62,trade_at=235,trades=30,
           bars=[Bar(0,100.5,100.0,100.3),Bar(60,100.3,99.95,100.0),
                 Bar(120,100.15,99.99,100.05),Bar(180,100.25,100.02,100.15)])
    a.update(kw);return a

class EntryTests(unittest.TestCase):
    def check(self,state,reason,**kw):
        r=evaluate(**inputs(**kw))
        self.assertEqual((r.state,r.reason),(state,reason))
        return r
    def test_ready_and_real_cost(self):
        r=self.check("READY","pullback_recovery_confirmed")
        self.assertLess(r.immediate_net,0)
        self.assertEqual(r.entry_ask,100.2)
    def test_initial_wait(self):
        self.check("WATCH","await_completed_bars",now=50,quote_at=45,trade_at=45)
    def test_weak_flow(self):
        self.check("WATCH","weak_buy_flow",buy_share=.4)
    def test_stale_quote(self):
        self.check("DATA_MISSING","stale_or_sparse_quote_trade",quote_at=180)
    def test_spread(self):
        self.check("WATCH","spread_or_cost",bid=99.9)
    def test_already_stopped(self):
        self.check("REJECT","stop_already_broken",bid=98.8,ask=98.9)
    def test_chase(self):
        self.check("WATCH","above_entry_range",bid=101,ask=101.1)
    def test_gap(self):
        a=inputs()["bars"];self.check("DATA_MISSING","missing_or_duplicate_bars",bars=[a[0],a[2],a[3]])
    def test_future_bar_cannot_confirm(self):
        a=inputs()["bars"];self.check("WATCH","await_completed_bars",now=125,quote_at=120,trade_at=120,bars=a)
    def test_expired(self):
        self.check("REJECT","expired",now=901,quote_at=901,trade_at=901)
    def test_new_low(self):
        a=inputs()["bars"];self.check("WATCH","await_support_retest",bars=a[:3]+[Bar(180,100.2,99.9,100.0)])
    def test_invalid_fields(self):
        self.check("DATA_MISSING","invalid_fields",bid=float('nan'))

if __name__=="__main__": unittest.main()
