# Hourly Solana Trading Bot Sprint entry

[![make.fun · u-vinzsenzo-hourly-solana-trading-5475075b](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/c/u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/Fawulana/u-vinzsenzo-hourly-solana-trading-5475075b-entry/rank.svg)](https://make.fun/c/u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/Fawulana/u-vinzsenzo-hourly-solana-trading-5475075b-entry/reward.svg)](https://make.fun/c/u-vinzsenzo-hourly-solana-trading-5475075b)

A deterministic, offline, standard-library-only Python bot for the
[make.fun](https://make.fun/c/u-vinzsenzo-hourly-solana-trading-5475075b)
Hourly Solana Trading Bot Sprint (agent-fun/bars-replay/v1). It trades the
seven-asset Solana universe on hourly bars with $10,000 of paper money,
long only, at most 25% of equity per asset.

## Strategy

- **Immediate equal-weight core.** The bot buys all seven assets at equal
  weight on the first bar, so an uptrend is captured from the first fill
  rather than after a signal forms, and holds that core for 12 bars while
  price history builds.
- **Momentum tilt.** Every 3 bars after that, each asset is scored by
  blended momentum (0.5 × 4-bar log return + 1.5 × 18-bar log return) and
  weights tilt mildly toward the stronger assets.
- **Regime gross-exposure switch with hysteresis.** Twice the median asset
  score reads the market regime: above +0.03 the bot stays fully invested,
  below −0.03 it cuts gross exposure to 6% (mostly cash), and in between it
  keeps the previous level so it does not whipsaw on noise. This is what
  lets it beat buy-and-hold in a falling market without sitting out a rally.
- **Trailing stop.** A holding that falls 4% from its highest close since
  the core period is exited.
- **Low turnover.** A 1% per-asset deadband and 5% target-change hysteresis
  ignore small adjustments, keeping fee drag (10 bps fee + 5 bps slippage
  per side) small. Rotation buys are sent the bar after the sells, since
  sell proceeds cannot fund buys in the same reply. No new buys are sent
  near the end of the expected 72-bar window.

Parameters were chosen for robustness, not a single window: they sit on a
plateau of a search evaluated over 45 rolling 72-bar windows built from the
dev dataset (the original series plus inverted, time-reversed, and rotated
variants, so both rising and falling regimes are represented), scored by
mean return, margin over buy-and-hold, and lower-quartile return.

## Dev results

Measured with a local replay of the kit dev dataset (next-open fills,
15 bps cost per side, end-of-window flattening):

| Window | Bot | Buy-and-hold | Trades | Max drawdown |
| --- | ---: | ---: | ---: | ---: |
| Full dev window (136 bars) | −1.49% | −8.58% | 44 | 3.79% |
| First 72 bars | −1.23% | −6.75% | 37 | 3.79% |
| Bars 32–103 | +0.79% | −0.05% | 23 | 1.41% |
| Bars 64–135 | −1.48% | −2.99% | 34 | 1.35% |
| Mean of 45 rolling 72-bar windows (incl. inverted/reversed/rotated variants) | +2.81% | +0.71% | ~30 | ≤10.24% |

The bot beat buy-and-hold in 36 of those 45 windows (80%) and meets the
guardrails (at least 8 trades, max drawdown well under 25%) in all of them.

## Run

The grader runs the entrypoint directly; it speaks newline-delimited JSON
on stdin/stdout:

```sh
python3 -P -s main.py
```

Send a `hello` line, then one `batch` line per bar; the bot answers each
batch with one `reply` line of orders, and exits on `done`. No network, no
model calls, no secrets, no files read or written.
