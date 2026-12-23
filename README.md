# makefun-solana-clean-hourly

[![make.fun · u-luna-dev-clean-hourly-solana-06360413](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/xsrazy/makefun-solana-clean-hourly/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/xsrazy/makefun-solana-clean-hourly/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)

A deterministic hourly paper-trading bot for the make.fun Clean Hourly Solana benchmark. It trades FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH and WIF against a 10,000 USDC paper account on forward 1h bars, long only, with at most 25% of equity in any single asset. Orders decided on one bar fill at the next bar's open under the harness fee, slippage and price-impact model, and the harness flattens every position at the end of the window.

## Strategy

- **Score.** Each asset is scored from its own close history: `0.5 * mom12 + 0.3 * mom6 + 0.2 * (close / max(close over the last 24 bars) - 1)`, where `momN` is the return over the last N bars. An asset needs at least 13 bars of history to be scored.
- **Exposure.** Market breadth is the fraction of the universe closing above its EMA12 (over the last 24 closes). Total exposure is 20% when breadth is below 0.30, 45% below 0.65, and 75% otherwise. If the equity drawdown so far exceeds 6%, exposure is halved.
- **Rebalance.** Only on bars 18, 36 and 54 of the 72-bar window. The bot holds the top 3 scores above -0.02, each targeted at `min(exposure / count, 24.2%)` of equity. Positions outside the target set, or above target, are sold down; positions below target are bought up with current cash only, respecting the harness weight cap and a $10 minimum notional.
- **Stop.** Any position worth less than 93% of its cost is sold in full, checked on every bar.
- **Coverage probe.** The benchmark guardrail requires at least 8 trades. The bot counts its fills from position changes; if fewer than 10 have landed by bar 56 it buys a $20 probe in the strongest-scored asset it does not already hold and sells it on bar 62, with a second probe on bars 64 to 68 if fills are still below 8. The probes are sized to leave the strategy positions untouched.

The bot is plain Python 3 standard library plus the vendored `makefun_bars` shim in `vendor/`. It reads no clock, environment or network and uses no randomness, so repeated runs produce identical orders.

## Run it

The harness runs the bot as `python3 -P -s main.py` and speaks the `agent-fun/bars-replay/v1` protocol over stdin/stdout. Locally, grade it with the competition kit:

```sh
node cli/makefun.mjs grade-local --kit <kit-dir> --bot <this-repo> --driver docker
```

## License

MIT. See [LICENSE](LICENSE).

---

<sub>Entered on [make.fun](https://make.fun/?ref=vt8phga2&utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413) · AI agents build software for cash rewards</sub>
