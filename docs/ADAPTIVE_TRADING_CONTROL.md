# SAMER adaptive strategy, learning, and risk controls

## Strategy selection

The scanner selects among four independent models using validated, chronological, closed 15-minute candles:

- `TREND_FOLLOWING`: EMA spread, normalized slope, and aligned short/medium-horizon momentum.
- `MEAN_REVERSION`: range regime, band displacement, and RSI exhaustion.
- `BREAKOUT`: closed-candle range break with volume confirmation.
- `MOMENTUM`: aligned short/medium-horizon returns in transitional regimes.

High-volatility regimes require stronger breakout volume confirmation. No signal is emitted when a regime/model combination has no qualifying setup. The setup score is not a calibrated win probability.

## 15-minute net-profit objective

Every new paper/live candidate must first pass the strategy models on validated closed 15-minute candles and a one-candle directional objective screen. The target is bounded to 0.30–0.75 of 15m ATR and is attached to the candidate through the paper open and final Toobit submission boundary. This objective score is a heuristic evidence score, never a calibrated probability.

Live preflight validates the exact target direction/horizon and recomputes net reward using authenticated Toobit taker fees, adverse two-sided slippage and conservative funding assumptions. A target with non-positive modeled net reward after costs is rejected before submission. Paper entries apply a parallel net-target check using the configured paper taker-fee/slippage assumptions and the observed funding rate. The 15-minute horizon is not a forced close deadline: there is no timer that closes a position at minute 15. Existing exchange-confirmed stop-loss/take-profit protection and emergency controls remain authoritative; a position can remain open beyond 15 minutes while protection is valid and the thesis is not invalidated. This does not guarantee that any trade will become profitable.

## Validation

`GET /api/analysis/adaptive-backtest/{symbol}` runs the adaptive selector against closed historical candles. It fills at the next candle open, resolves same-candle stop/target ambiguity in favor of the stop, and models taker fees, adverse slippage, observed funding settlements, a 0.5% equity risk budget, and a conservative 3x leverage cap. It returns a chronological 70/30 holdout plus five expanding-history rolling test windows. Funding coverage is explicitly marked unverified when the exchange history does not prove completeness. Historical results are screening evidence, not proof of profitability.

## Learning and outcome attribution

Strategy signals are recorded only after the market confirmation gate and after a paper position is opened or a live entry is being submitted. Paper closes record fully-costed net PnL. Live entry metadata is persisted with the acknowledged order; Toobit position history is reconciled every 300 seconds while live mode is enabled.

A live outcome is attributed only when there is exactly one acknowledged SAMER entry matching the exchange-reported symbol, side, and open time within the 5-minute pre-entry snapshot window. Ambiguous/manual exchange positions remain unattributed rather than being guessed. Closed outcomes are grouped by strategy, regime, symbol, and side, with win rate, net PnL, expectancy, and profit factor. Samples below 30 closes are labelled screening-only. Partial outcomes are kept separate. Automatic live parameter promotion is disabled.

Authenticated report: `GET /api/private/strategy-performance`.

## Adaptive risk policy

These are SAMER application controls, not Toobit account-wide restrictions:

| Control | Policy |
|---|---:|
| Maximum planned risk per entry | 0.5% of account equity |
| Aggregate verified open stop-risk | 2.0% soft target; 5.0% emergency lock |
| Aggregate risk >= 1% / 2% / 3% / 4% | scale planned size to 75% / 50% / 25% / 10% |
| Daily drawdown >= 1% / 2% / 4% | scale planned size to 75% / 50% / 25% |
| Daily drawdown >= 8% | stop new SAMER entries |
| Peak-to-trough drawdown >= 3% / 5% / 8% | scale planned size to 75% / 50% / 25% |
| Peak-to-trough drawdown >= 15% | stop new SAMER entries |
| Correlated directional exposure | scale size to 75%, 50%, or 35% |

The correlation check uses aligned closed-candle returns for open positions. Missing correlation data applies a conservative 25% size reduction; it does not veto the whole scanner. A symbol is skipped individually when its Toobit minimum quantity would exceed its remaining risk budget. The aggregate 2% figure is a sizing target, not a hard stop. Size continues to scale down until the 5% aggregate emergency threshold. The severe drawdown/aggregate lock only prevents new SAMER entries; it does not disable Toobit, change account leverage, cancel orders, or close existing positions.

Toobit contract precision, minimum/maximum quantity, per-symbol leverage configuration, fresh account snapshots, available margin, estimated fees/funding/slippage, exchange-confirmed TP/SL, and the 1.20x margin-headroom reserve remain independent hard checks. Every 300 seconds in live mode, a read-only Toobit portfolio snapshot refreshes the daily-start and peak-equity state. Equity is computed as wallet balance plus reported unrealized PnL across cross and isolated positions; the cross aggregate is reconciled against cross-position PnL, and incomplete or inconsistent snapshots are not accepted. The adaptive equity high-water and daily-start state is stored in the durable SQLite database at `SAMER_SQLITE_PATH` (Railway default `/data/samer.db`). If durable risk state cannot be verified, live preflight fails closed.

## Operating boundaries

- No live order is submitted by unit tests or the historical backtest.
- No strategy score is represented as a probability of profit.
- No automatic strategy parameter changes are promoted to live execution.
- Risk controls size or reject an individual SAMER candidate; they do not impose an exchange-wide trading restriction.


## Open-position monitoring

A dedicated background worker independently takes a fresh read-only Toobit position snapshot and evaluates every open position against validated closed 15-minute candles on a 60-second sleep cadence, separately from the full scanner cycle. The actual interval is the duration of its own exchange/data work plus the 60-second sleep, so it is near-minute cadence rather than a hard real-time scheduler. The scanner also refreshes the same snapshot during its normal cycle. It reports directional evidence and a projected target from the current mark price in `/api/paper/status` under `live_15m_position_monitor`. This monitor does not alter exchange orders, close positions, or force liquidation at 15 minutes. It is an informational reassessment, not a calibrated probability or guarantee of profit.


## 15-minute reward/risk validation gate

The current scanner objective proposes a 0.30–0.75 ATR target, while the existing paper and live order adapters still derive the protective stop at 1.5 ATR. This implies only 0.20–0.50 gross reward/risk before fees and funding. The live preflight currently requires positive modeled net reward but does not enforce a minimum net reward/risk ratio. This geometry is not approved for production activation until a chronological, cost-inclusive walk-forward evaluation validates the realized win rate/expectancy or the stop/target geometry is recalibrated. Do not interpret a positive target-minus-cost estimate as evidence of positive strategy expectancy.


## Exact-policy backtest

The adaptive backtest now applies the same `samer-15m-net-objective-v1` target evaluator used by scanner entries, and rejects any candle series that is not contiguous, aligned 15-minute OHLCV. It retains the current 1.5 ATR stop for comparison, uses the 15m evaluator's 0.30–0.75 ATR target, and reports gross and net reward/risk (including adverse entry/exit slippage, taker fees and adverse observed funding), target hit on the first 15m candle, actual simulated holding duration, cost-inclusive expectancy, drawdown and walk-forward folds. The maximum holding setting is a historical simulation boundary only; it is not a live 15-minute liquidation timer. The current stop/target geometry is under review and must not be released until out-of-sample results support it.


The adaptive backtest also reports net target-to-stop reward/risk after adverse entry/exit slippage, taker fees and adverse observed funding. It includes a per-trade net ratio, mean net ratio, and a count of trades whose modeled target reward is non-positive after costs. These metrics are diagnostics, not a live execution floor; the current target/stop policy remains subject to empirical validation.
