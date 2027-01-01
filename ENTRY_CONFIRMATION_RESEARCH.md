# PC recommendation entry confirmation (shadow v1)

Purpose: investigate adverse price movement immediately after a recommendation.
This does not alter live or paper-order execution, existing strategy thresholds,
stored records, or Telegram notifications. READY is a shadow research label.

Integration on the actual Windows checkout:
- Import evaluate(), Bar and Config from pc_entry_confirmation.py. Adapt fields
  from the current running code, not an older public notifier.
- Assign a persistent candidate ID and signal timestamp, keep the original range,
  stop and target fixed, and preserve the original baseline decision.
- On every real refresh, offer current observed best bid/ask (with server
  timestamp), deduplicated recent trade notional buy share/count/latest timestamp,
  and actual completed post-signal one-minute candles. No invented data.
- Log WATCH/READY/REJECT/DATA_MISSING, exact reason, theoretical bid/ask execution
  cost, and timestamps to a separate research table. No order API and no extra
  market requests if the shared cache already has the required data.
- A candidate crossing the original stop before entry is rejected; no chase
  outside its original range. Expire after 15 minutes. Default thresholds are
  provisional hypotheses, not calibrated or approved production conditions.
- Compare original candidate's first available executable ask against the first
  later shadow READY ask, using identical exits, costs, and matched time windows.
  Report missed/nonfillable candidates as well as executed ones. Measure 1/3/5m
  adverse/favorable excursions, stop and target-first hits, 24/48h net returns,
  sample size, maximum drawdown and missing data. Include a time-separated
  holdout. Do not promote the gate until sufficient validation demonstrates
  improvement.
- Existing unavailable chart/quote/trade coverage is distinct from actual
  market conditions. A gap is DATA_MISSING, not a failed trade or a confirmed buy.

Run pure unit tests: python -m unittest -v test_pc_entry_confirmation
All fixtures are synthetic; tests verify decisions, not profitability.

## January 2 revision: immediate low-base accumulation is the primary candidate

The user clarified that the recommendation itself arrives late, frequently near
the start of a pullback; do not require waiting for a post-alert pullback. Use
evaluate_early() as the primary new shadow candidate and evaluate() only as a
separate delayed comparator. Run the early detector across ALL eligible KRW
markets each scan, not merely on already-generated recommendations. Use completed
pre-scan candles, the contemporaneous order book, two disjoint completed trade
windows, relative volume and signed OBV change. A READY signal occurs immediately
on evidence at an observed low base; no post-detection candles are required.
Historical low is not a prediction of the future bottom.

The latest requested notification behavior is immediate recommendation upon
credible detection; not a second delayed confirmation. During shadow validation
measure lead time against baseline, how often initial price falls after the
signal, reduction in 1/3/5m adverse movement and later net outcomes. Preserve
original strategy capture, exclusions, data gaps, and paper-only safety. Actual
Windows code needs adapter and replay checks before activation. Do not copy
synthetic threshold success into a real-world performance claim.
