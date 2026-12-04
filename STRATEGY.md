# STRATEGY.md — BTC Ledger bot

## Idea in one paragraph

Buy the basket on day one, then defend it. The bot spends 33% of its
holdings on each of ETH, SOL and RAY against BTC on the first step (99%
invested, 1% BTC buffer), then holds with two hard exits and **no
re-entry**. The 15-minute alt/BTC ratios are too noisy for active
trend-trading: in backtests on the practice window, every EMA/momentum
variant scored below buy-and-hold (whipsaw + 0.3% fee per trade), while
plain buy-and-hold kept 1.0544 BTC of score. So the bot takes the
buy-and-hold upside and only spends trades on downside protection.

## Decisions, per candle line

The bot reads one BTC-quoted 15-minute candle per line
(`{"asset","t","open","high","low","close","volume":"0"}`) and answers
exactly one JSON decision before the next line. It keeps its own ledger
in exact integers (pBTC for BTC, 1e-12 units for quantities), replicating
the harness fill rules: a buy/sell decided on step *k* fills at the
asset's next candle open with a 0.3% fee, so pending fills are applied
when the asset's next line arrives, using that line's open.

1. **Entry (steps 0–2, once per asset, no re-entry).** Buy 33% of total
   holdings (`E`, BTC balance + positions at latest closes). If a 33%
   spend does not fit the free BTC (balance less pending buy spends),
   fall back to 25%, then 20%; otherwise hold. The 20% floor is the
   protocol minimum; the retry window covers a sizing refusal on step 0.
2. **Per-asset trailing stop.** Track the peak close since entry. Sell
   100% of the position when `close / peak - 1 <= -5%`.
3. **Portfolio circuit breaker.** Track the equal-weight basket index
   (mean of `close / first close` across ETH, SOL, RAY, anchored at 1.0
   on entry). Sell 100% of the position when the index falls 3.5%
   below its peak. This fires when all three assets fall together,
   before any single asset reaches its own 5% stop.
4. **Otherwise hold.** No momentum entries, no EMA crosses, no
   mean-reversion, no re-entry after an exit. Every exit is final:
   positions still held at the end are closed by the harness at the
   latest close.

## Why these numbers

Tested on the practice window (2026-12-01T00:15Z–2026-12-04T00:00Z,
288 steps) with an exact integer replica of the house ledger engine,
plus four synthetic stress windows (trend inverted, time-reversed,
shuffled returns, flat):

| variant (practice score) | up | inverted | reversed | shuffled | flat |
|---|---:|---:|---:|---:|---:|
| buy-and-hold basket | 1.0544 | 0.8231 | 0.8233 | 1.0337 | 0.9882 |
| **this bot (5% stop + 3.5% breaker)** | **1.0544** | **0.9438** | **0.9185** | **1.0116** | **0.9882** |
| active EMA/momentum (best) | 0.9905 | — | — | — | — |
| mean-reversion (best) | 0.9959 | — | — | — | — |

- A 5% trailing stop never fired on the practice window (worst
  per-asset pullback was RAY at 4.7%), so the bot keeps the full
  buy-and-hold score when the market rises, and exits ~5–6% into a
  sustained fall instead of riding it to −10%.
- Tighter stops (3%) cost 0.07 BTC of score in the rising window;
  wider stops (8%) give up most of the downside protection.
- The 3.5% breaker was picked over 2.5%/3.0% because the practice
  basket's own worst drawdown was 2.45% — a tighter breaker would risk
  dumping a rising basket on a normal pullback.
- No re-entry: re-buying after a stop fired churned 12–18 trades in
  the shuffled window and scored worse than staying out.

## Determinism

No randomness, no wall clock, no network, no environment input. All
state is a pure function of the candle stream; float use is limited to
signal ratios (peak/index comparisons) computed identically on every
run. Two runs on the same practice feed produce byte-identical
decision logs (verified).

## Practice result

- Final BTC: **1.0809** (1,080,864,247,063 pBTC)
- Worst drawdown: **2.451%**
- Score (final × (1 − drawdown)): **1.0544 BTC**
- Filled trades: **3** (one buy per asset; no exit fired)
