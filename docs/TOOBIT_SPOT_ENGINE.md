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

## Private SAMER routes
- GET /api/private/toobit/spot/status
- GET /api/private/toobit/spot/exchange-info
- GET /api/private/toobit/spot/account
- GET /api/private/toobit/spot/order?client_order_id=...
- GET /api/private/toobit/spot/trades?symbol=...
- POST /api/private/toobit/spot/order-test
- POST /api/private/toobit/spot/reconcile/{idempotency_key}

All routes require internal bearer authentication. Reconciliation is read-only at the exchange and persists only exact order/fill evidence.

## Explicitly not enabled
- No live Spot order placement, cancellation or amendment.
- No production deployment from this draft PR.
- No claims of complete portfolio accounting: third-asset fee conversion rates and portfolio inventory integration remain incomplete. Trade pagination is bounded to ten pages and explicitly reports incomplete history when the cap is reached.
- No Futures execution changes.

## Remaining release gates
1. All CI checks green on the latest head.
2. Authenticated read-only verification against the actual Toobit account.
3. Bounded trade-history pagination and reconciliation recovery for incomplete pages.
4. Integration of per-asset reservations with the order lifecycle and exchange reconciliation.
5. Wire the new Spot strategy/sizing library into a live-data read-only evaluator and independent worker; add durable Spot drawdown/correlation risk state, exits/protection, independent kill switch and reporting.
6. Separate explicit approval before implementing or enabling live order transport.

Credentials are read from environment variables only; never commit secrets or log credential material.
