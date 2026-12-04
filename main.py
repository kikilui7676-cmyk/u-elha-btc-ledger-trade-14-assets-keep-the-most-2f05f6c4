#!/usr/bin/env python3
"""BTC Ledger bot: equal-weight basket (ETH/SOL/RAY vs BTC) with downside guards.

Reads one BTC-quoted 15-minute candle per line on stdin (JSON) and answers
exactly one decision line per candle on stdout:
  {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}

Strategy (see STRATEGY.md): buy 33% of holdings in each of ETH, SOL, RAY
on the first step, then hold with two exits and no re-entry:
  * per-asset trailing stop: sell all when the close falls 5% below the
    peak close since entry;
  * portfolio circuit breaker: sell all when the equal-weight basket index
    falls 3.5% below its peak.
The bot tracks its own BTC balance, positions and pending fills in exact
integers (pBTC / 1e-12 units), replicating the ledger's fill rules, so its
position-size math matches the engine. Fully deterministic: no randomness,
no clocks, no I/O besides stdin/stdout, no state beyond the candle stream.
"""

import sys
import json

SCALE = 10 ** 12            # pBTC per BTC; also 1e-12 units per whole unit
STEP_MS = 15 * 60 * 1000
ASSETS = ("ETH", "SOL", "RAY")

BUY_PCT = 33                # % of total holdings per asset at entry
STOP_PCT = 0.05             # per-asset trailing stop, fraction below peak
BREAKER_PCT = 0.035         # portfolio circuit breaker, fraction below peak
FEE_NUM = 9970              # 0.3% fee: keep 9970/10000


def after_fee(x):
    return x * FEE_NUM // 10000


def value(qty, price):
    return qty * price // SCALE


class Bot:
    def __init__(self):
        self.btc = SCALE                    # BTC balance, pBTC (model)
        self.qty = {a: 0 for a in ASSETS}   # position quantities, 1e-12 units
        self.latest = {}                    # latest close per asset, pBTC
        self.base = {}                      # first close seen per asset
        self.peak = {a: 0 for a in ASSETS}  # peak close since entry
        self.holding = {a: False for a in ASSETS}
        self.basket_peak = 1.0              # basket index is 1.0 at entry by
        # construction (each asset's first close / itself), so anchor the
        # circuit-breaker peak there instead of the first computed value
        self.pending = []                   # (asset, side, amount, step)
        self.bought = set()                 # assets successfully bought once
        self.t0 = None                      # close time of the first step seen
        self.step = -1                      # current step index, relative to t0

    # -- internal ledger: apply fills the engine already executed ---------
    def _apply_pending(self, asset, open_price, step):
        """Apply this asset's pending order from the previous step, which
        filled at this step's open before this line was sent."""
        rest = []
        for (a, side, amount, decided) in self.pending:
            if a == asset and decided == step - 1:
                if side == "buy":
                    q = after_fee(amount) * SCALE // open_price
                    if q:
                        self.btc -= amount
                        self.qty[a] += q
                else:
                    gross = value(amount, open_price)
                    self.btc += after_fee(gross)
                    self.qty[a] -= amount
            else:
                rest.append((a, side, amount, decided))
        self.pending = rest

    def _drop_stale_pending(self, step):
        """Orders decided two or more steps ago that never filled were
        rejected by the engine (asset had no candle at the next step)."""
        self.pending = [p for p in self.pending if p[3] > step - 2]

    # -- portfolio model --------------------------------------------------
    def _equity(self):
        e = self.btc
        for a in ASSETS:
            if self.qty[a] and a in self.latest:
                e += value(self.qty[a], self.latest[a])
        return e

    def _free_btc(self):
        """BTC available for a new buy: balance less spends of buys still
        waiting to fill (matches the engine's insufficient_btc check)."""
        waiting = sum(p[2] for p in self.pending if p[1] == "buy")
        return self.btc - waiting

    def _basket_index(self):
        """Equal-weight index of latest closes, normalised to first closes."""
        tot = 0.0
        n = 0
        for a in ASSETS:
            if a in self.latest and a in self.base and self.base[a]:
                tot += self.latest[a] / self.base[a]
                n += 1
        return tot / n if n else 0.0

    # -- decisions --------------------------------------------------------
    def decide(self, asset, t, open_price, close_price):
        if self.t0 is None:
            self.t0 = t - (t % STEP_MS)
        step = (t - self.t0) // STEP_MS
        self.step = step
        self._drop_stale_pending(step)
        self._apply_pending(asset, open_price, step)
        self.latest[asset] = close_price
        if asset not in self.base:
            self.base[asset] = close_price

        # Entry: first steps only, 33% of holdings into each asset. The
        # retry window (steps 0-2) covers a buy the bot's own sizing
        # refused on step 0; once an asset is bought it is never re-bought.
        if step <= 2 and not self.holding[asset] and asset not in self.bought:
            return self._try_buy(asset, BUY_PCT)

        # Guard state.
        if close_price > self.peak[asset]:
            self.peak[asset] = close_price
        basket = self._basket_index()
        if basket > self.basket_peak:
            self.basket_peak = basket

        if self.holding[asset]:
            drawdown = close_price / self.peak[asset] - 1.0 if self.peak[asset] else 0.0
            basket_dd = basket / self.basket_peak - 1.0 if self.basket_peak else 0.0
            if drawdown <= -STOP_PCT or basket_dd <= -BREAKER_PCT:
                self.holding[asset] = False
                self._record_sell(asset)
                return {"action": "sell", "pct": 100}
        return {"action": "hold"}

    def _try_buy(self, asset, pct):
        """Buy pct% of holdings if the spend fits in free BTC, else try
        smaller whole percents down to the 20% minimum; else hold."""
        equity = self._equity()
        free = self._free_btc()
        for p in (pct, 25, 20):
            spend = equity * p // 100
            if spend > 0 and spend <= free:
                self.holding[asset] = True
                self.bought.add(asset)
                self.peak[asset] = self.latest[asset]
                self.pending.append((asset, "buy", spend, self.step))
                return {"action": "buy", "pct": p}
        return {"action": "hold"}

    def _record_sell(self, asset):
        """Record the pending sell of the whole position at the latest close
        (the engine caps the quantity at the position, so asking for 100%
        of holdings always closes it)."""
        equity = self._equity()
        want = equity  # pct 100
        q = want * SCALE // self.latest[asset] if self.latest[asset] else 0
        q = min(q, self.qty[asset])
        if q > 0:
            selling = sum(p[2] for p in self.pending
                          if p[1] == "sell" and p[0] == asset)
            if self.qty[asset] - selling > 0:
                self.pending.append((asset, "sell", q, self.step))


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            out.write('{"action":"hold"}\n')
            out.flush()
            continue
        try:
            msg = json.loads(line)
            asset = msg["asset"]
            t = int(msg["t"])
            open_price = int(msg["open"])
            close_price = int(msg["close"])
            if asset not in ASSETS or open_price <= 0 or close_price <= 0:
                raise ValueError("bad candle")
            decision = bot.decide(asset, t, open_price, close_price)
        except Exception:
            decision = {"action": "hold"}
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
