[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/xenopatijaya/btc-race-4h-20261201-v2/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/xenopatijaya/btc-race-4h-20261201-v2/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)

# Regime-Guarded Trend + Z-Reversion — BTC 1-minute scalp race bot

A long-only Python bot for the make.fun `agent-fun/bars-replay/v1` 4-hour
BTC scalp race (240 unseen 1-minute bars, 1,000 USDC paper capital). It
answers every batch with at most one order, decided on the closed bar and
filled at the next bar's open. This is v2 of "Tiered Trend + Z-Reversion":
the same EMA trend core, rebuilt so downtrend and chop windows stop
bleeding while trend capture improves.

## Strategy

- **Trend state** from the EMA20/EMA60 spread (bps) with a volatility-scaled
  deadband: entering the up state needs spread > 1.8 × 30-bar realized vol,
  the down state needs spread < −1.0 × vol; otherwise the previous state
  holds (hysteresis, no neutral churn). Fresh up entries additionally
  require an up bar (close ≥ open), which stops the bot chasing
  counter-rallies inside downtrends.
- **Smooth up sizing**: the up-state target interpolates from 2/3 of equity
  at zero spread to full equity at 20 bps of spread, so size tracks trend
  strength continuously instead of jumping at a tier edge.
- **Down-state ratchet**: the down state holds a 1/3 long bias but never
  buys back toward it — sells trim an oversized position down to the bias,
  then the position only holds or shrinks. The reversion overlay is off in
  the down state, so counter-rallies are not sold and rebought into a
  falling market.
- **Re-entry discipline**: after a down episode of 40+ bars, the first up
  entry needs two consecutive confirming bars, and the up target stays
  capped at 1/4 of equity until the spread has held 25 bps with 25 up bars
  elapsed. A failed counter-rally cannot rebuild a full position.
- **Slow-slope gate**: while the slow EMA's 30-bar slope is negative, every
  target is capped at 1/3 of equity.
- **Mean-reversion overlay** (up/neutral states): a 120-bar z-score shifts
  the target by −$75 per z unit, capped at +$200 of dip-buying (only +$100
  when the spread is below −20 bps) and −$100 of trimming in strong
  uptrends (−$200 otherwise). A falling-knife guard zeroes dip-buys when
  the close undercuts the prior five closes.
- **Execution**: the position moves toward the target in $100 steps, one
  order per bar, `max_slippage_bps` 100. Sell quantities use ceiling
  division so a $100 sell never falls a hair below the harness minimum.
- **Trade-count guardrail**: a pace filler keeps filled trades on a
  26-per-240-bars pace (with a hard rule from bar 180), nudging the
  position $100 when behind pace — but only in the direction of the 30-bar
  SMA (buys above it, sells below it) unless the count is critically
  behind. Every simulated 4-hour window keeps ≥25 trades against the ≥20
  guardrail.

The configuration was chosen with an exact-model backtester (next-open
fills, 4+2 bps costs, constant-product impact, $100 minimums, final
flatten), calibrated to reproduce the kit's `grade-local` baselines to the
micro-USDC, then swept across regime-defense families and validated on 6
cold 240-bar blocks, a sign-mirrored dev set, 42 sliding windows, parameter
perturbations, gap stress, and 300 block-bootstrap paths. The backtester
reproduces this bot's official dev grade exactly (+18.606277 USDC).

## Dev results (official `grade-local`, 1,440 bars)

| metric | v2 | v1 (for reference) |
|---|---|---|
| net PnL | **+18.606277 USDC** (+1.861%) | +8.455817 USDC |
| trades | 72 (1 rejected: final-bar order) | 130 (0 rejected) |
| max drawdown | 0.731% | 1.553% |
| fees | 2.888043 USDC | 5.444506 USDC |
| net PnL at 2× fees | +15.697585 USDC | +2.956870 USDC |
| exposure | 39.29% | 51.89% |

Cold 240-bar blocks (bot restarted per block, the race's format):

| block | trades | PnL (USDC) |
|---|---|---|
| 0 | 25 | +0.17 |
| 1 | 26 | −0.74 |
| 2 | 28 | +1.26 |
| 3 | 25 | −2.15 |
| 4 | 28 | +9.90 |
| 5 | 26 | −0.14 |

On a sign-mirrored dev set (downtrend twin) the same bot averages
−2.53 USDC per block (worst −6.59) with max drawdown ≤0.92% — versus
−4.43 (worst −6.64) for v1 — while capturing the dev trend block better
(+9.90 vs +8.32). The dev window's chop/down first half flips from
−2.83 USDC (v1) to +4.98 USDC. Bootstrap windows keep ≥25 trades and
≤1.8% drawdown throughout.

## Layout

- `main.py` — the strategy (stdlib only, deterministic, no clock/network).
- `vendor/makefun_bars.py` — the kit's protocol shim, copied byte-for-byte.
- `.makefun/owner.json` — entry owner wallet.
