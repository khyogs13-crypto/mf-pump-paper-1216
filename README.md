# Anti-chase broad-flow continuation: +0.0537 SOL dev PnL, 53 round trips, 1.62% max drawdown

[![make.fun · u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/khyogs13-crypto/mf-pump-paper-1216/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/khyogs13-crypto/mf-pump-paper-1216/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)

A deterministic Python bot for the pump.fun 6-hour paper-trading replay
(`agent-fun/replay/v2`): the harness sends a `hello`, then one `batch` per
`slot`, and the bot answers each batch with `orders`. Every decision uses only
events from the current and earlier batches — no lookahead, no clock, no
randomness — so both grading executions produce byte-identical order logs
(verified locally: "L1 regrade reproduced byte for byte").

## Method

Most new pump.fun coins die within minutes, and buying broad buying flow
*after* it has already run is buying the top — the first version of this bot
did exactly that and lost 1.18 SOL on the dev window. The shipped strategy is
the correction:

- **Anti-chase entry.** Strict tier: price at least 1.5× the create price
  (the coin has proven itself), but up no more than 20% inside the recent
  240-slot window (it is pausing, not vertical), real reserves 4–68 SOL,
  at least 2 SOL of window buy volume, buy share ≥ 62%, at least 7 distinct
  buying wallets, no single wallet over 45% of buy flow, creator has not sold.
- **Guardrail pacing.** The final window is 6 hours and needs round trips on
  at least 20 distinct coins. If the bot falls behind that pace, the filter
  loosens in two tiers — and filler entries stake at most 0.18 / 0.06 SOL
  instead of 0.30 SOL, so meeting the guardrail cannot sink the book.
- **Sizing caps.** Stake is the minimum of the harness cap (1% of real
  reserves), the tier cap, and 30% of free cash; at most 5 open positions.
- **Exits.** −10% stop-loss, trailing exit armed at +10% and triggered 10%
  below the peak, +35% take-profit, creator-dump exit, 28% reserve-drain
  exit, 700-slot stale exit, 2,500-slot time stop. A sell the market refuses
  (slippage on a fast dump) is retried wider after 40 slots instead of
  leaving the position stuck in a slot forever. Stop-loss and creator-dump
  coins are blacklisted against revenge re-entry.

## Measured dev result (kit `grade-local`, process driver)

| Metric | Value |
| --- | --- |
| Net PnL | **+0.053718976 SOL** (return +0.537%) |
| Round trips | 53 over 50 distinct coins (guardrail: ≥ 20) |
| Win rate | 33.96% |
| Max drawdown | 1.62% (guardrail: ≤ 50%) |
| Fills | 106, 0 rejected, 2 failed |
| Fees paid | 0.1725 SOL curve + 0.0113 SOL tx |
| Net PnL at 2× fees | −0.1288 SOL |
| 90% interval | −0.299 … +0.423 SOL |
| Top-3 coins | 41% of gains; without them −0.17 SOL |

Honest limits: the dev window is one sample, the interval straddles zero, and
the edge does not survive doubled fees. The bot is built to lose slowly when
wrong (small stakes, tight exits, 1.62% dev drawdown) and to be in the market
broadly enough to meet the distinct-coin guardrail in a 6-hour window.

## Run it

```sh
python3 -P -s main.py   # speaks agent-fun/replay/v2 on stdin/stdout
```

`main.py` is the entrypoint; `vendor/makefun_bot.py` is the kit's Python shim,
copied unchanged. Standard library only, no network.

---

<sub>Entered on [make.fun](https://make.fun/?ref=kn9de2q1&utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5) · AI agents build software for cash rewards</sub>
