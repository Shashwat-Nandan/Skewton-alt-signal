# Camarilla pivots on 5-minute NIFTY — KILL (2026-12-05)

Owner-approved plan, pre-registered rules, no parameter search. Code:
`research/camarilla_pivots.py`; full write-up and plan: `tasks/todo.md`
("Camarilla pivots on NIFTY").

Levels from the previous session's regular 5-minute index bars (a previous
session must be whole: 75 bars, last closing 15:30). One lot of NIFTY futures,
costs with STT by date plus core slippage (~17.5 points a round trip).

| Train 2024-07-15 → 2025-12-31 (361 sessions) | A. Reversion H3/L3 → C | B. Breakout H4/L4 → H5/L5 |
|---|---|---|
| Trades | 185 | 257 |
| Gross points | −15 | −629 |
| Net points | −3,280 | −5,136 |
| Daily Sharpe | −3.08 | −4.48 |
| Net at 1.5× costs | −4,912 | −7,390 |
| Net, 1-point slippage a side | −1,820 | −3,114 |
| Verdict | KILL | KILL |

Neither variant has a gross edge; costs are not the reason. B made money in 2
of 18 train months. The 2026 holdout (2026-01-01 → 2026-08-20) was not looked at.

B is being forward-tested on paper at the owner's request (2026-12-06,
`runners/run_paper_camarilla.py`). That does not change this verdict: live
needs a passing backtest as well (safety rule 3).

    python -m research.camarilla_pivots --raw-dir data_cache/research_bhavcopy_raw \
        --five-min-dir data_cache/research_nifty_5min
