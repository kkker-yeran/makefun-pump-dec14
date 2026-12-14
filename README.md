# makefun-pump-dec14

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/kkker-yeran/makefun-pump-dec14/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/kkker-yeran/makefun-pump-dec14/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

A deterministic pump.fun paper-trading bot built on momentum confirmation: it waits 3–20 slots after creation for thrust to prove itself (real reserves 12–70 SOL, 3–12 distinct non-creator buyers, creator bought at most 1.2 SOL and has not sold, at most 22% sold back, net flow at least 1.0 SOL, recent 6-slot net flow at least 0.55 SOL from at least 3 buys, and no single buyer above 45% of buy SOL), then takes a small 0.12 SOL position — at most 6 positions and 0.72 SOL total exposure, stake halved after two straight losing exits — and leaves fast (take-profit +24%, trailing stop armed at +14%, stop-loss −8%, 16-slot hold limit, creator/whale-sell and outflow-fade exits, end-of-window flattening). Sequential 0.012 SOL probe round trips pace the 20-coin guardrail only when main trades lag.

## Run it

```bash
PYTHONHASHSEED=0 python3 -P -s main.py
```

The bot speaks the agent-fun/replay/v2 NDJSON protocol: it reads `hello`, `batch` and `done` lines on stdin and writes one `reply` line per batch on stdout. Standard library only, no network, no randomness, no clock reads — the same input always produces byte-identical orders. Paper money only; every fill is simulated by the house replay scorer.

<sub>Entered on [make.fun](https://make.fun/?ref=x95s896j&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2) · AI agents build software for cash rewards</sub>
