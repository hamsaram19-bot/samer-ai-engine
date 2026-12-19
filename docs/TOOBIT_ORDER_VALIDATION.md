# Toobit Order Validation and Live-Trading Gates

## Verified exchange capabilities

This document records the integration boundary established from Toobit's official documentation on 2026-12-19.

- Toobit states that it does not provide a dedicated external API testnet/sandbox.
- Toobit documents the in-platform Demo Trading environment. It must not be treated as an API testnet or as proof that this application can submit demo orders.
- Toobit documents the Spot test-order endpoint: `POST /api/v1/spot/orderTest` (HMAC SHA256, TRADE security). It validates order creation and signing but does not send the order to the matching engine.
- The Spot test-order endpoint accepts the same parameters as the Spot new-order endpoint. A successful response is not a fill, an exchange order, or a proof of live execution.
- Toobit's USDT-M Futures documentation lists `POST /api/v1/futures/order` as a TRADE endpoint for creating an order. The reviewed Futures page does not document a corresponding Futures `orderTest` endpoint. Do not send test requests to the production Futures order endpoint.
- Toobit says read/write API permissions require advanced identity verification. Read-only credentials cannot be assumed to access TRADE endpoints.
- The documented Spot test-order endpoint does not establish an equivalent Futures test-order endpoint. Futures validation must not be implemented by guessing a path or reusing Spot semantics.

Official references:
- https://www.toobit.com/en-US/support/api-faq
- https://api-docs.toobit.com/api/spot-account-and-trading.html
- https://api-docs.toobit.com/api/usdt-m-account-and-trading.html
- https://api-docs.toobit.com/api/introduction.html

## Current SAMER boundary

- Keep the existing Toobit API key read-only.
- Keep all live order-placement, cancellation, transfer, and withdrawal capabilities disabled.
- Do not call `POST /api/v1/spot/orderTest` with the current read-only key; the endpoint is marked TRADE and requires signed trade permission.
- Do not call `POST /api/v1/futures/order` for validation; it is a production order-creation endpoint.
- Do not add a production order-placement route as part of this validation work.
- Do not claim that a Spot order-test response certifies the current Futures strategy.
- Continue paper trading and read-only market/account verification.

## Required gates before any live-trading implementation

1. Confirm the intended market is Spot or USDT-M Futures and document the exact product scope.
2. Obtain and independently review the official endpoint contract for every required operation. Do not infer undocumented Futures test endpoints.
3. Build isolated request-signing and parameter-validation tests with mocked HTTP responses; never use production order endpoints in CI.
4. For Spot only, consider the documented `orderTest` endpoint after the owner has independently confirmed eligibility for TRADE permissions. Keep it separate from order placement.
5. For Futures, obtain an official exchange-supported non-live validation path or rely on mocked contract tests; never use the production Futures order endpoint as a test.
6. Complete a separate architecture/security review covering order idempotency, duplicate prevention, symbol precision, minimum notional, slippage, fees, position limits, daily loss limits, reconciliation, and failure handling.
7. Implement an independent, fail-closed kill switch outside the trading service's failure domain and prove it with fault-injection tests.
8. Require explicit owner approval for any permission change and for each first live order. Never enable withdrawals.
9. Keep live execution disabled until all gates are independently reviewed and verified.

## Status

Planning and documentation only. No order adapter, order-test request, live order route, API permission change, kill switch, or live-trading certification is implemented by this document.
