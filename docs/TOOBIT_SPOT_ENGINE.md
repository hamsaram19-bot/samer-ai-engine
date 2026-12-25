# SAMER Independent Toobit Spot Engine — Release 1

This release introduces an isolated Spot adapter. It does not import, mutate, or reuse the Futures order lifecycle.

Included:
- Private Spot status, account balance and exchange metadata routes.
- HMAC-SHA256 signed requests using Toobit's ordered form-parameter convention.
- Exchange symbol status, LOT_SIZE and PRICE_FILTER validation using Decimal.
- Correct Toobit MARKET BUY semantics: quantity means quote-asset spend (e.g. USDT).
- Exchange orderTest endpoint. It validates but does not send an order to the matching engine.
- Live order submission is not implemented or enabled.

Environment: existing TOOBIT_LIVE_API_KEY, TOOBIT_LIVE_API_SECRET and SAMER_INTERNAL_API_TOKEN only. No credentials in source/logs.

Routes:
- GET /api/private/toobit/spot/status
- GET /api/private/toobit/spot/exchange-info
- GET /api/private/toobit/spot/account
- POST /api/private/toobit/spot/order-test

All routes require internal bearer authentication.

Before live release, implement durable order intents and ledger, idempotency and ambiguous-write reconciliation, asset inventory and balance reservations, fee-aware sizing, spot risk policy, exit/protection supervision, kill-switch integration, and read-after-write verification. Validate with orderTest and authenticated read-only account state first.
