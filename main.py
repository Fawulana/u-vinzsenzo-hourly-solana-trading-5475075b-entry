#!/usr/bin/env python3
"""Hourly Solana trading bot for the make.fun bars-replay protocol.

Strategy (deterministic, offline, standard library only):
  * Enter immediately at equal weight across the universe, so an uptrend is
    captured from the first fill instead of waiting for a signal.
  * Hold that equal-weight core for the first 12 bars while history builds.
  * Every 3 bars after that, score each asset by blended momentum
    (0.5 * 4-bar log return + 1.5 * 18-bar log return), tilt weights
    mildly toward the stronger assets, and read the market regime from
    twice the median score: above +0.03 stay fully invested, below -0.03
    cut gross exposure to 6% (mostly cash), in between keep the previous
    gross level (hysteresis, so the bot does not whipsaw on noise).
  * A per-asset trailing stop exits a holding that falls 4% from its
    highest close since the warm-up period.
  * Small target changes are ignored (deadband + hysteresis) to keep
    turnover, and therefore fees, low. When a rotation sells first, the
    matching buys are sent on the next bar, because sell proceeds cannot
    fund buys in the same reply.
  * No new buys in the last bars of the expected 72-bar window.

The bot speaks agent-fun/bars-replay/v1: one JSON line in (hello, then a
batch per bar, then done), one JSON reply line out per batch.
"""

import json
import math
import sys

WARM_BARS = 12          # equal-weight core while history builds
REBAL_EVERY = 3         # bars between target recomputations
MOM_FAST = 4            # fast momentum horizon (bars)
MOM_SLOW = 18           # slow momentum horizon (bars)
W_FAST = 0.5
W_SLOW = 1.5
TILT = 0.6              # strength of the momentum weight tilt
REGIME_HI = 0.03        # 2 * median score above this: fully invested
REGIME_LO = -0.03       # below this: cut gross exposure
GROSS_LO = 0.06         # gross exposure in a confirmed downtrend
TRAIL_STOP = 0.04       # exit a holding 4% below its peak close
DEADBAND = 0.01         # ignore per-asset moves under 1% of equity
HYSTERESIS = 0.05       # ignore target changes under 5% total weight
MAX_SLIPPAGE_BPS = 10000
NO_BUY_AFTER = 69       # relative bar after which no new buys are sent


def median(values):
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.max_weight = hello["caps"]["max_weight_bps"] / 10000.0
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}
        self.latest = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.gross = 1.0
        self.target = None
        self.last_decision = -10 ** 9
        self.peak = {s: 0.0 for s in self.symbols}
        self.followup = False
        self.counter = 0

    def value(self, symbol):
        """Current position value in quote units at the latest close."""
        qty = self.positions.get(symbol, 0)
        price = self.latest.get(symbol)
        if qty <= 0 or price is None:
            return 0.0
        meta = self.meta[symbol]
        scale = 10 ** (self.quote_scale - meta["qty_scale"] - meta["price_scale"])
        return qty * price * scale

    def score(self, symbol):
        closes = self.closes[symbol]
        if len(closes) < 2:
            return 0.0
        now = closes[-1]
        fast_ref = closes[-1 - MOM_FAST] if len(closes) > MOM_FAST else closes[0]
        slow_ref = closes[-1 - MOM_SLOW] if len(closes) > MOM_SLOW else closes[0]
        return W_FAST * math.log(now / fast_ref) + W_SLOW * math.log(now / slow_ref)

    def compute_target(self, rel):
        n = len(self.symbols)
        if rel < WARM_BARS:
            return {s: 1.0 / n for s in self.symbols}, False
        scores = {s: self.score(s) for s in self.symbols}
        med = median(list(scores.values()))
        regime = 2.0 * med
        if regime > REGIME_HI:
            self.gross = 1.0
        elif regime < REGIME_LO:
            self.gross = GROSS_LO
        weights = {
            s: math.exp(max(-3.0, min(3.0, TILT * (scores[s] - med))))
            for s in self.symbols
        }
        total = sum(weights.values())
        weights = {s: weights[s] / total for s in self.symbols}
        cap = min(self.max_weight, 0.25)
        target = {s: min(cap, self.gross * weights[s]) for s in self.symbols}
        for _ in range(4):
            excess = self.gross - sum(target.values())
            room = [s for s in self.symbols if target[s] < cap - 0.001]
            if excess <= 1e-9 or not room:
                break
            for s in room:
                target[s] = min(cap, target[s] + excess / len(room))
        stopped = False
        for s in self.symbols:
            if self.positions.get(s, 0) > 0 and s in self.latest:
                if self.latest[s] > self.peak[s]:
                    self.peak[s] = self.latest[s]
                if self.peak[s] > 0 and self.latest[s] < self.peak[s] * (1.0 - TRAIL_STOP):
                    target[s] = 0.0
                    self.peak[s] = 0.0
                    stopped = True
        return target, stopped

    def orders_for(self, target, rel, buys_only=False):
        orders = []
        equity = float(self.equity)
        if equity <= 0:
            return orders, False
        sells = []
        buys = []
        for s in self.symbols:
            current = self.value(s)
            wanted = target.get(s, 0.0) * equity
            diff = wanted - current
            if not buys_only and target.get(s, 0.0) == 0.0 and current >= self.min_notional:
                sells.append((s, self.positions[s]))
            elif not buys_only and diff < -DEADBAND * equity and current > 0:
                qty = int(self.positions[s] * (-diff) / current)
                if qty > 0 and -diff >= self.min_notional:
                    sells.append((s, qty))
            elif diff > DEADBAND * equity and rel < NO_BUY_AFTER:
                room = self.max_weight * equity - current
                amount = min(diff, room)
                if amount >= self.min_notional:
                    buys.append((s, amount))
        cash_left = float(self.cash)
        buy_total = sum(a for _, a in buys)
        constrained = buy_total > cash_left and bool(sells)
        if buy_total > cash_left and buy_total > 0:
            scale = max(cash_left, 0.0) * 0.999 / buy_total
            buys = [(s, a * scale) for s, a in buys]
        for s, qty in sells:
            self.counter += 1
            orders.append({
                "side": "sell",
                "client_id": "o%d" % self.counter,
                "symbol": s,
                "qty": str(int(qty)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
        for s, amount in buys:
            if amount < self.min_notional:
                continue
            self.counter += 1
            orders.append({
                "side": "buy",
                "client_id": "o%d" % self.counter,
                "symbol": s,
                "notional_quote_units": str(int(amount)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
        return orders[: self.max_orders], constrained

    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                close = int(bar["c"])
                self.closes[symbol].append(close)
                self.latest[symbol] = close
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        for s in self.symbols:
            if self.positions.get(s, 0) <= 0:
                self.peak[s] = 0.0
        rel = seq - self.warmup
        if rel < 0:
            return []
        # Trailing-stop peaks update every bar once the core period ends.
        stop_hit = False
        if rel >= WARM_BARS:
            for s in self.symbols:
                if self.positions.get(s, 0) > 0 and s in self.latest:
                    if self.latest[s] > self.peak[s]:
                        self.peak[s] = self.latest[s]
                    elif self.peak[s] > 0 and self.latest[s] < self.peak[s] * (1.0 - TRAIL_STOP):
                        stop_hit = True
        if self.followup and self.target is not None and not stop_hit:
            self.followup = False
            orders, _ = self.orders_for(self.target, rel, buys_only=True)
            if orders:
                return orders
        if self.target is not None and rel - self.last_decision < REBAL_EVERY and not stop_hit:
            return []
        target, stopped = self.compute_target(rel)
        if self.target is not None and not stopped and not stop_hit:
            change = sum(abs(target[s] - self.target[s]) for s in self.symbols)
            if change < HYSTERESIS:
                return []
        self.target = target
        self.last_decision = rel
        orders, constrained = self.orders_for(target, rel)
        self.followup = constrained
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            try:
                orders = bot.on_batch(msg)
            except Exception:
                orders = []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            try:
                out.write(json.dumps(reply, separators=(",", ":")) + "\n")
                out.flush()
            except OSError:
                return 0
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
