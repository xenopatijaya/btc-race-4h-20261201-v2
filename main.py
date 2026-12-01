"""Regime-Guarded Trend + Z-Reversion scalp bot for agent-fun/bars-replay/v1.

v2 of "Tiered Trend + Z-Reversion": same EMA20/60 trend core, rebuilt so the
downtrend and chop regimes stop bleeding while trend capture improves.

Strategy (long-only, one position, at most one order per batch):
  * Trend state from the EMA20/EMA60 spread in bps, with a volatility-scaled
    deadband (30-bar realized vol) and hold hysteresis: the up state needs a
    spread above 1.8x vol, the down state below -1.0x vol, otherwise the
    previous state holds. Fresh up entries require an up bar (close >= open)
    so the bot does not chase counter-rallies on down bars.
  * Smooth up sizing: the up-state target interpolates from 2/3 of equity at
    zero spread to full equity at 20 bps of spread, so size tracks trend
    strength continuously instead of jumping at a tier edge.
  * Down-state ratchet: the down state holds a 1/3 long bias but never buys
    back toward it -- sells trim an oversized position down to the bias and
    then the position only holds or shrinks (the pace filler aside). The
    z-reversion overlay is off in the down state, so counter-rallies are not
    sold-and-rebought in a falling market.
  * Re-entry discipline: after a down episode of 40+ bars, the first up entry
    needs two consecutive confirming bars, and the up target stays capped at
    1/4 of equity until the spread has held 25 bps with 25 up bars elapsed --
    failed counter-rallies inside a downtrend cannot rebuild a full position.
  * Slow-slope gate: while the slow EMA's 30-bar slope is negative, every
    target is capped at 1/3 of equity.
  * Mean-reversion overlay (up/neutral states): a 120-bar z-score adjusts the
    target by -$75 per z unit, capped at +$200 of dip-buying (only +$100 when
    the spread is below -20 bps) and -$100 of trimming in strong uptrends
    (-$200 otherwise). A falling-knife guard zeroes dip-buys when the close
    undercuts the prior five closes.
  * The position moves toward the target in $100 steps, one order per bar.
  * A pace filler guarantees the race's >=20-trade guardrail: when filled
    trades lag a 26-per-240-bars pace it nudges the position $100, but only
    in the direction of the 30-bar SMA (buys above it, sells below it) unless
    the trade count is critically behind late in the window.

Every batch echoes its seq with the orders decided on that bar; fills land
at the next bar's open. The bot reads time only from bars, uses no
randomness, and keeps all money math in integer micro-USDC.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

D100 = 100_000_000          # $100 in micro-USDC: order step and minimum
MIN_NOTIONAL = 100_000_000  # harness minimum buy/sell notional
MAX_SLIP = 100              # max_slippage_bps sent with every order

FAST = 20                   # fast EMA span
SLOW = 60                   # slow EMA span
VOL_MULT_UP = 1.8           # up deadband = VOL_MULT_UP * 30-bar vol
VOL_MULT_DOWN = 1.0         # down deadband = VOL_MULT_DOWN * 30-bar vol
UP_SMOOTH = 20.0            # bps of spread where up sizing reaches full equity
TIER2_SPREAD = 25.0         # bps of spread that confirms a re-entry
DOWN_NUM = 1                # down-state bias = DOWN_NUM/DOWN_DEN of equity
DOWN_DEN = 3
REENTRY_NUM = 1             # post-down-episode up cap = REENTRY_NUM/REENTRY_DEN
REENTRY_DEN = 4
REENTRY_MIN_BARS = 25       # up bars before the re-entry cap can clear
DOWN_EPISODE_MIN = 40       # down-episode length that arms re-entry discipline
DOWN_UP_CONFIRM = 2         # confirming bars for up entry after a long down episode
SLOPE_LB = 30               # slow-EMA slope lookback (bars)
SLOPE_CAP_NUM = 1           # target cap while slope < 0: SLOPE_CAP_NUM/SLOPE_CAP_DEN
SLOPE_CAP_DEN = 3
Z_W = 120                   # z-score window (bars)
Z_UNIT = 75_000_000         # target micro-USDC per z unit
Z_CAP = 2 * D100            # max dip-buy adjustment
Z_CAP_DOWN = D100           # dip-buy cap when spread < -CAP_SPREAD
Z_TRIM_CAP = D100           # trim cap when spread > +CAP_SPREAD
CAP_SPREAD = 20.0           # bps where the tighter reversion caps apply
KNIFE_GUARD = 5             # no dip-buy if close < min of prior this many closes
PACE = 26                   # filler pace: filled trades per 240 bars
PACE_CAP = 26               # filler stops once this many trades filled
FILLER_ALIGN = 30           # filler trades only with the SMA of this many closes


def sell_qty_for(dollars, close, held_qty):
    """Qty worth at least `dollars` at `close` (ceiling + dust guard)."""
    q = (dollars * 10**7 + close - 1) // close + 10
    return q if q < held_qty else held_qty


def buy_order(symbol, amt):
    return {"side": "buy", "symbol": symbol,
            "notional_quote_units": amt, "max_slippage_bps": MAX_SLIP}


def sell_order(symbol, qty):
    return {"side": "sell", "symbol": symbol,
            "qty": qty, "max_slippage_bps": MAX_SLIP}


class RegimeGuardedTrend:
    def __init__(self):
        self.symbol = "CBBTC"
        self.ef = None
        self.es = None
        self.af = 2.0 / (FAST + 1)
        self.aslow = 2.0 / (SLOW + 1)
        self.state = 0          # 1 up, 0 neutral, -1 down
        self.pending = 0
        self.streak = 0
        self.closes = []
        self.es_hist = []
        self.trades = 0         # own filled orders seen so far
        self.was_down = False
        self.reentry = False
        self.up_bars = 0
        self.down_bars = 0
        self.last_down_episode = 0
        self.sustain_ct = 0

    def on_hello(self, state):
        symbols = state.hello.get("symbols") or []
        names = [s["symbol"] for s in symbols]
        if "CBBTC" in names:
            self.symbol = "CBBTC"
        elif names:
            self.symbol = names[0]

    def on_batch(self, state, batch):
        # Count fills of earlier orders carried by this batch.
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled" and not fill.get("client_id", "").startswith("_"):
                self.trades += 1

        bar = None
        for b in batch.get("bars", []):
            if b.get("symbol") == self.symbol:
                bar = b
                break
        if bar is None:
            return []           # gap batch: no bar to decide on

        close = int(bar["c"])
        open_ = int(bar["o"])
        c = float(close)
        self.closes.append(close)
        if self.ef is None:
            self.ef = c
            self.es = c
        else:
            self.ef += self.af * (c - self.ef)
            self.es += self.aslow * (c - self.es)
        self.es_hist.append(self.es)

        if state.warming_up:
            return []           # history built; orders would be rejected

        k = state.seq - state.warmup_bars
        equity = state.equity
        cash = state.cash
        held = state.positions.get(self.symbol)
        qty = held.qty if held else 0
        pos_val = state.value(self.symbol, qty) if qty > 0 else 0
        closes = self.closes

        spread = (self.ef - self.es) / self.es * 10000.0
        db_up = 0.0
        db_down = 0.0
        if len(closes) >= 31:
            rets = [(closes[i] / closes[i - 1] - 1.0) * 10000.0
                    for i in range(len(closes) - 30, len(closes))]
            m = sum(rets) / len(rets)
            vol = math.sqrt(sum((r - m) * (r - m) for r in rets) / len(rets))
            db_up = VOL_MULT_UP * vol
            db_down = VOL_MULT_DOWN * vol

        want = 1 if spread > db_up else (-1 if spread < -db_down else 0)
        if want == 0:
            want = self.state   # hold hysteresis
        if want == 1 and self.state != 1:
            if close < open_:
                want = 0        # fresh entries only on up bars
            elif self.was_down and spread <= db_up:
                want = 0

        if want == self.state:
            self.streak = 0
            self.pending = want
        else:
            if want == self.pending:
                self.streak += 1
            else:
                self.pending = want
                self.streak = 1
            need = 1
            if want == 1 and self.was_down and self.down_bars >= DOWN_EPISODE_MIN:
                need = DOWN_UP_CONFIRM
            if self.streak >= need:
                prev = self.state
                self.state = want
                self.streak = 0
                if prev == -1 and want != -1:
                    self.last_down_episode = self.down_bars
                if want == -1:
                    self.was_down = True
                if want == 1:
                    if self.was_down and self.last_down_episode >= DOWN_EPISODE_MIN:
                        self.reentry = True
                        self.up_bars = 0
                        self.sustain_ct = 0
                    self.was_down = False
        if self.state == -1:
            self.down_bars += 1
        else:
            self.down_bars = 0

        if self.state == 1:
            base = 2.0 / 3.0
            f = base + (1.0 - base) * min(1.0, max(0.0, spread / UP_SMOOTH))
            target = int(equity * f)
        elif self.state == -1:
            target = equity * DOWN_NUM // DOWN_DEN
        else:
            target = 0

        # Re-entry cap: after a long down episode, size stays capped until
        # the spread confirms the new uptrend.
        if self.state == 1 and self.reentry:
            self.up_bars += 1
            if spread >= TIER2_SPREAD:
                self.sustain_ct += 1
            else:
                self.sustain_ct = 0
            if self.sustain_ct >= 1 and self.up_bars >= REENTRY_MIN_BARS:
                self.reentry = False
            else:
                cap = equity * REENTRY_NUM // REENTRY_DEN
                if target > cap:
                    target = cap

        # Slow-slope gate: cap every target while the slow EMA falls.
        if len(self.es_hist) > SLOPE_LB:
            past = self.es_hist[-SLOPE_LB - 1]
            slope = (self.es - past) / past * 10000.0
            if slope < 0.0:
                cap = equity * SLOPE_CAP_NUM // SLOPE_CAP_DEN
                if target > cap:
                    target = cap

        # Mean-reversion overlay (never in the down state).
        if len(closes) >= Z_W and self.state != -1:
            w = closes[-Z_W:]
            mean = sum(w) / Z_W
            var = sum((x - mean) * (x - mean) for x in w) / Z_W
            sd = math.sqrt(var)
            if sd > 0:
                z = (c - mean) / sd
                cap_buy = Z_CAP_DOWN if spread < -CAP_SPREAD else Z_CAP
                cap_trim = Z_TRIM_CAP if spread > CAP_SPREAD else Z_CAP
                adj = -z * Z_UNIT
                if adj > cap_buy:
                    adj = float(cap_buy)
                if adj < -cap_trim:
                    adj = float(-cap_trim)
                if adj > 0 and len(closes) >= KNIFE_GUARD + 1:
                    if close < min(closes[-KNIFE_GUARD - 1:-1]):
                        adj = 0.0   # falling knife: no dip-buy
                target += int(adj)
                if target < 0:
                    target = 0
                if target > equity:
                    target = equity

        orders = []
        if self.state == -1 and target > pos_val:
            target = pos_val    # down-state ratchet: never buy back
        if target > pos_val:
            amt = target - pos_val
            if amt > D100:
                amt = D100
            if amt > cash:
                amt = cash
            if amt >= MIN_NOTIONAL:
                orders = [buy_order(self.symbol, amt)]
        elif target < pos_val:
            diff = pos_val - target
            if target == 0 and diff <= D100:
                orders = [sell_order(self.symbol, qty)]
            else:
                amt = diff if diff < D100 else D100
                if amt >= MIN_NOTIONAL:
                    orders = [sell_order(self.symbol, sell_qty_for(amt, close, qty))]

        # Pace filler: keep filled trades on a 26-per-240-bars pace, trading
        # with the 30-bar SMA unless the count is critically behind.
        if not orders:
            needed = (k + 1) * PACE // 240
            if needed > PACE_CAP:
                needed = PACE_CAP
            behind = self.trades < needed
            hard = k >= 180 and self.trades < 22
            if behind or hard:
                force = hard or k >= 210
                buy_ok = True
                sell_ok = True
                if len(closes) >= FILLER_ALIGN and not force:
                    sma = sum(closes[-FILLER_ALIGN:]) / FILLER_ALIGN
                    buy_ok = c > sma
                    sell_ok = c < sma
                if qty > 0 and (pos_val >= target or cash < MIN_NOTIONAL):
                    if sell_ok:
                        if pos_val <= D100:
                            orders = [sell_order(self.symbol, qty)]
                        else:
                            orders = [sell_order(self.symbol, sell_qty_for(D100, close, qty))]
                elif cash >= MIN_NOTIONAL:
                    if buy_ok:
                        orders = [buy_order(self.symbol, D100)]
                elif qty > 0 and sell_ok:
                    orders = [sell_order(self.symbol, qty)]
        return orders


def main():
    bot = RegimeGuardedTrend()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()
