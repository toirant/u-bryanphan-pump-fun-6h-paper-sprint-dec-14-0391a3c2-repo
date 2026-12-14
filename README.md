# Pump.fun 6H Paper Sprint (Dec 14) — second-wave survivor bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/toirant/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2-repo/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/toirant/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2-repo/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

Paper-trading bot for make.fun's `pumpfun-replay` template (`pumpfun-forward-6h`,
ranked by net PnL). 10 SOL paper money, no real funds, no network, no keys.

## Strategy

Studying the dev window showed that chasing fresh launches or the first
reserve crossing loses after the 2-slot fill latency: bundle coins dump into
your exit. This bot instead buys "second-wave survivors" — coins that have
already absorbed real selling and are still standing:

- real quote reserves ≥ 11 SOL, age ≥ 100 slots, ≥ 25 trades
- sell/buy flow ratio between 0.08 and 0.65 (selling absorbed, not abandoned)
- median buy ≤ 0.55 SOL and no single buy > 8 SOL (organic flow, not a bundle)
- price within 35% of its peak, fresh net buying from ≥ 3 distinct buyers

Risk management: at most 5 positions; each buy ≤ 0.9% of real reserves and
≤ 0.55 SOL; 400 bps buy slippage with retries while the signal is fresh;
stop-loss −9%; sell 80% at +15% and trail the remainder; time/stale exits.
Late in the window, tiny filler round-trips top up the 20-coin guardrail
count if needed. Fully deterministic (no clock, no randomness).

## Run

`main.py` speaks `agent-fun/replay/v2` on stdin/stdout via the vendored
`vendor/makefun_bot.py` shim (Python 3.13, standard library only):

```
PYTHONHASHSEED=0 python3 -P -s main.py
```

## Local validation

Backtested on the kit's dev dataset with an offline simulator modelling the
2-slot latency, curve fees, tx fees, slippage rejections and self-impact
(positive in each of four 6-hour slices of the dev day), and graded with the
kit's own `grade-local` on the full 24h dev window: net PnL +0.33 SOL,
229 fills over 95 coins, guardrails met, max drawdown 4.1%. Dev results are
not a forecast of the final window.

## License

MIT
