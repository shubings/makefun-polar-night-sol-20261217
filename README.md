# Polar Night SOL Hourly Sprint

![make.fun](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242.svg)
![rank](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/shubings/makefun-polar-night-sol-20261217/rank.svg)
![reward](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/shubings/makefun-polar-night-sol-20261217/reward.svg)

Competition: [the bounty page](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242)

A deterministic hourly-bars paper-trading bot for the 72-hour Solana replay (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF). It scores each symbol on 3h/12h/36h momentum plus an 8h/21h EMA trend gap, penalised by downside volatility, then holds the top 3 positive-score names with score-proportional weights capped at 24% each. Total exposure follows market breadth — 92% when at least five symbols trend up over 12h, less as breadth narrows, and full cash when nothing rises — and halves after a 10% equity drawdown. Positions are cut at a 4.5% stop-loss (with an 8-hour re-entry cooldown) or by a trailing stop that arms at +7%; rotations run every 4 hours, buys shrink when modelled pool price impact exceeds 1.5%, and a late-window guardrail keeps the trade count above the 8-trade minimum. Paper money only — no wallet, no real orders, no network, no randomness.

## Run

```bash
python3 main.py
```

The grader drives `main.py` over stdin/stdout with the agent-fun/bars-replay/v1 protocol (vendored shim in `vendor/makefun_bars.py`); identical bars produce identical orders.
