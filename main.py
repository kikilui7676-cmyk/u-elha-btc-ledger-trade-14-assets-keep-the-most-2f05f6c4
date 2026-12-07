#!/usr/bin/env python3
"""BTC Ledger bot — buy-and-hold basket with hard downside exits.

Reads one BTC-quoted 15-minute candle per line on stdin
({"asset","t","open","high","low","close","volume":"0"}) and answers
exactly one JSON decision per line on stdout before the next line.

Strategy (see STRATEGY.md): on the first three steps, buy an
equal-weight basket of ETH, SOL and RAY against BTC (33% of total
holdings each, falling back to 25% then 20% when the free BTC does
not cover it). Afterwards hold, with two hard exits and no re-entry:
a 5% trailing stop per asset, and a 3.5% circuit breaker on the
equal-weight basket index. Every exit sells the whole position.

All money is exact integers: pBTC (1e-12 BTC) for BTC amounts and
1e-12 units for asset quantities. The bot keeps its own replica of
the house ledger so it can size orders against total holdings E:
a buy/sell decided now fills at the asset's next candle open with
a 0.3% fee, so pending fills are applied when that asset's next
line arrives, using that line's open. No randomness, no clock,
no network: the decision stream is a pure function of the candles.
"""

import json
import sys
from fractions import Fraction

ASSETS = ("ETH", "SOL", "RAY")

START_PBTC = 10 ** 12          # 1 BTC of paper money, in pBTC
QTY_PER_UNIT = 10 ** 12        # quantities count 1e-12 units
FEE_NUM = 9970                 # 0.3% fee: keep 9970 of every 10000
FEE_DEN = 10000

ENTRY_PCTS = (33, 25, 20)      # buy sizing ladder, % of total holdings
ENTRY_STEPS = 3                # entry window: steps 0, 1, 2
STOP_NUM = 19                  # trailing stop: sell when close*20 <= peak*19
STOP_DEN = 20                  #   (a 5% fall from the peak close)
BREAKER_NUM = 193              # basket breaker: sell when index*200 <= peak*193
BREAKER_DEN = 200              #   (a 3.5% fall from the index peak)


def after_fee(amount):
    return amount * FEE_NUM // FEE_DEN


def value_of(qty, price):
    return qty * price // QTY_PER_UNIT


class Book:
    """The bot's own replica of the house ledger for one asset."""

    def __init__(self):
        self.qty = 0            # position, 1e-12 units
        self.pending_buy = 0    # pBTC spend waiting to fill
        self.pending_sell = 0   # quantity waiting to fill
        self.latest_close = 0   # last close seen, pBTC per unit
        self.seen = 0           # lines seen for this asset (= step index)
        self.entered = False    # a buy was decided for this asset
        self.peak = 0           # peak close since entry


class Bot:
    def __init__(self):
        self.balance = START_PBTC
        self.books = {a: Book() for a in ASSETS}
        self.anchor = {}        # asset -> close at basket completion
        self.index_peak = None  # peak of the basket index (Fraction)

    def holdings(self):
        total = self.balance
        for book in self.books.values():
            if book.qty and book.latest_close:
                total += value_of(book.qty, book.latest_close)
        return total

    def basket_index(self):
        """Mean of close/anchor across the basket, once it is complete."""
        if len(self.anchor) != len(ASSETS):
            return None
        total = Fraction(0)
        for asset in ASSETS:
            book = self.books[asset]
            total += Fraction(book.latest_close, self.anchor[asset])
        return total / len(ASSETS)

    def decide(self, line):
        asset = line["asset"]
        book = self.books[asset]
        open_price = int(line["open"])
        close = int(line["close"])

        # 1. Settle this asset's pending fills at this line's open.
        if book.pending_buy:
            spend = book.pending_buy
            book.pending_buy = 0
            bought = after_fee(spend) * QTY_PER_UNIT // open_price
            if bought:
                self.balance -= spend
                book.qty += bought
        if book.pending_sell:
            qty = book.pending_sell
            book.pending_sell = 0
            book.qty -= qty
            self.balance += after_fee(value_of(qty, open_price))

        book.latest_close = close
        step = book.seen
        book.seen += 1

        # 2. Entry: steps 0-2, once per asset, no re-entry.
        if not book.entered and step < ENTRY_STEPS:
            reserved = sum(b.pending_buy for b in self.books.values())
            free = self.balance - reserved
            total = self.holdings()
            for pct in ENTRY_PCTS:
                spend = total * pct // 100
                if spend <= free:
                    book.pending_buy = spend
                    book.entered = True
                    book.peak = close
                    if not self.anchor and all(
                        b.entered for b in self.books.values()
                    ):
                        # Basket complete: anchor the index at 1.0 here.
                        for name in ASSETS:
                            self.anchor[name] = self.books[name].latest_close
                        self.index_peak = Fraction(1)
                    return {"action": "buy", "pct": pct}
            return {"action": "hold"}

        # 3. Exits, only while holding a position (and none pending out).
        if book.qty > 0 and not book.pending_sell:
            if close > book.peak:
                book.peak = close
            if close * STOP_DEN <= book.peak * STOP_NUM:
                book.pending_sell = book.qty
                return {"action": "sell", "pct": 100}
            index = self.basket_index()
            if index is not None:
                if index > self.index_peak:
                    self.index_peak = index
                if index * BREAKER_DEN <= self.index_peak * BREAKER_NUM:
                    book.pending_sell = book.qty
                    return {"action": "sell", "pct": 100}

        return {"action": "hold"}


def main():
    bot = Bot()
    out = sys.stdout
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            line = json.loads(raw)
        except ValueError:
            out.write('{"action":"hold"}\n')
            out.flush()
            continue
        decision = bot.decide(line)
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
