# Pump.fun 6H Paper Sprint bot

[![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/ellenhuang-makefun/pump-fun-6h-paper-sprint-dec24/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/ellenhuang-makefun/pump-fun-6h-paper-sprint-dec24/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)

Competition: https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b

A deterministic paper-trading bot for the pumpfun-replay harness. It trades
10 SOL of paper money on a 6-hour pump.fun replay, ranked by net PnL after
fees. No real funds are traded.

## Strategy

- Completion runners: curves that reached deep real reserves fast, with
  almost no sell volume and a committed but not sole top buyer. Adds only
  as real reserves progress, up to a capped total cost.
- Proven dips: curves with many distinct buyers and a high peak reserve,
  down 16-42% from peak and recovering on fresh buyers.
- Qualifiers: tiny 0.012 SOL round trips to clear the 20-coin guardrail.
- Exits bank 60% of a winner at +65-90%, trail the rest, stop losers near
  -20%, and leave a runner whose reserves stall. At most three main
  positions are opened, and none once equity falls below 8.6 SOL.

Sizing respects the 1%-of-real-reserve order cap, the 5-position cap, and
roughly 125 bps of curve fees a side plus transaction fees. Decisions use
only events already seen in earlier batches: no lookahead.

## Run

The grader runs `main.py` (Python 3.13, standard library only) speaking
agent-fun/replay/v2 over stdin/stdout, using the vendored shim in
`vendor/makefun_bot.py`.
