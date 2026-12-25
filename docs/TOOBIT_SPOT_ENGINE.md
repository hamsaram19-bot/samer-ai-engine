# SAMER Independent Toobit Spot Engine

This is an isolated Spot subsystem. Futures routes and execution remain separate.

## Implemented in this draft PR
- Authenticated private Spot metadata and account reads.
- HMAC-SHA256 signed requests using ordered Toobit query/form parameters.
- Exchange symbol, lot-size, price-tick and minimum-notional validation.
- Non-executing Toobit orderTest integration.
- Durable SQLite order intent/fill ledger with idempotency and exact exchange identity.
- Authenticated read-only order query by origClientOrderId.
- Authenticated account trade history reads with bounded fromId pagination and exact-match reconciliation.
- Durable per-asset inventory reservation primitive with fresh balance snapshots, concurrency serialization and evidence-backed release/consume transitions.
- FIFO realized-PnL calculator that accounts for fees in base, quote or a third asset with an explicit conversion rate.
- Spot long-only adaptive strategy module reuses the shared regime-aware trend/mean-reversion/breakout/momentum selector; SHORT signals are neutralized for Spot.
- Spot sizing logic includes quote-balance caps, aggregate risk headroom, order-book/trade-flow confirmation, spread limits, ATR-based stop/target geometry, fee/slippage estimates and exchange precision/min-notional checks.
- An independent read-only Spot worker is wired into the FastAPI startup/shutdown lifecycle. It reads authenticated account balances, verifies complete quote-asset valuation for all non-zero assets, reads fresh 15m candles/depth/trades, records durable Spot drawdown/concentration state, and evaluates configured Spot symbols without submitting orders.
- Durable managed-position risk ledger records exact exchange-evidenced BUY/SELL fill IDs, weighted-average entry, stop/target geometry, fee/slippage-adjusted stop risk, idempotent partial fills, and partial/full closes. The read-only worker now includes this managed open stop risk in aggregate candidate sizing instead of hard-coding zero. Candidate signals also share one deterministic portfolio risk budget per cycle, so parallel market scans cannot each spend the same remaining headroom. The ledger does not submit or protect exchange orders; exact-fill lifecycle wiring is still a release gate.\n- Wallet holdings are valued in the configured quote asset; unknown/unpriced assets, stale conversion books, malformed balances, or stale market inputs fail the cycle closed. Concentration snapshots include all non-quote holdings; the candidate's open-stop-risk input remains zero until SAMER Spot-managed position lifecycle exists, rather than falsely treating all wallet holdings as bot-managed stop risk.

## Private SAMER routes
- GET /api/private/toobit/spot/status
- GET /api/private/toobit/spot/exchange-info
- GET /api/private/toobit/spot/account
- GET /api/private/toobit/spot/order?client_order_id=...
- GET /api/private/toobit/spot/trades?symbol=...
- POST /api/private/toobit/spot/order-test
- POST /api/private/toobit/spot/reconcile/{idempotency_key}
- GET /api/private/toobit/spot/worker-status

All routes require internal bearer authentication. Reconciliation is read-only at the exchange and persists only exact order/fill evidence.

## Read-only worker configuration
The worker is disabled unless `SAMER_TOOBIT_SPOT_READ_ONLY_WORKER_ENABLED=true`. When enabled, set `SAMER_SPOT_SYMBOLS` to a comma-separated allowlist (for example `BTCUSDT,ETHUSDT`), and optionally set `SAMER_SPOT_QUOTE_ASSET` (default `USDT`), `SAMER_SPOT_ASSET_CLUSTERS` (JSON map of asset to correlation cluster), `SAMER_SPOT_WORKER_INTERVAL_SECONDS` (15–300 seconds), and the bounded risk/cost variables `SAMER_SPOT_PER_TRADE_RISK_PCT`, `SAMER_SPOT_MAX_PORTFOLIO_RISK_PCT`, `SAMER_SPOT_MAX_QUOTE_ALLOCATION_PCT`, `SAMER_SPOT_FEE_BPS_PER_SIDE`, and `SAMER_SPOT_SLIPPAGE_BPS_PER_SIDE`. It requires `SAMER_SQLITE_PATH` and the existing Toobit API credentials. The worker-status route is authenticated. The enable flag is intentionally not set by this PR.

## Explicitly not enabled
- No live Spot order placement, cancellation or amendment. The read-only worker cannot call any order-submission route.
- No production deployment from this draft PR.
- No claims of complete portfolio accounting: third-asset fee conversion rates and portfolio inventory integration remain incomplete. Trade pagination is bounded to ten pages and explicitly reports incomplete history when the cap is reached.
- No Futures execution changes.

## Remaining release gates
1. All CI checks green on the latest head.
2. Authenticated read-only verification against the actual Toobit account.
3. Bounded trade-history pagination and reconciliation recovery for incomplete pages.
4. Integration of per-asset reservations with the order lifecycle and exchange reconciliation.
5. Integrate durable per-asset inventory reservations into the orchestrated order lifecycle; add timestamped third-asset fee conversion, Spot exits/protection, independent kill switch and reporting.
6. Separate explicit approval before implementing or enabling live order transport.

Credentials are read from environment variables only; never commit secrets or log credential material.
