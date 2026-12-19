# Toobit execution preflight — locked state

## Current implementation

`app/live_execution.py` is a local validation scaffold only. It normalizes Toobit perpetual symbols, applies supplied contract tick/step/minimum filters, validates order fields and client order IDs, and returns a prepared order description.

It intentionally contains no HTTP transport, no Toobit signing/client code, no order-placement or cancellation endpoint, and no credentials access. Its `submit` and `cancel` methods always raise `LiveExecutionBlocked`. Environment variables and credentials cannot bypass these source-code gates.

## What this does not certify

- It is not a live execution adapter and cannot send an order.
- It does not retrieve authoritative exchange filters or verify their freshness.
- It does not implement exchange time synchronization, HMAC request signing, rate-limit handling, retry/idempotency reconciliation, order-status/fill polling, partial-fill handling, or protective stop management.
- It does not validate the Toobit Futures order lifecycle. Toobit has no documented external Futures API testnet in the currently reviewed materials; the in-product demo is not evidence that this application can use a demo API.
- It is not an independent kill switch. The kill-switch design and fault-injection matrix remain documentation only.

## Release gates before any live capability

1. Obtain and review current official Toobit Futures API documentation and exact contract filters.
2. Implement the execution transport behind a separate, source-controlled release gate; never use the production Futures order endpoint for test calls.
3. Build and independently review signing, timestamp/recvWindow handling, IP allowlisting, secret isolation, request redaction, rate limiting, idempotent client IDs, order reconciliation and partial-fill handling.
4. Implement a kill switch in a separate failure domain with authenticated fail-closed control, external watchdog, operator procedure and independently witnessed fault-injection results.
5. Test all validation and lifecycle cases using mocks and local fixtures. Because an external Futures API testnet is unavailable, clearly distinguish mock validation from exchange-certified behavior.
6. Keep the current Toobit key read-only. If a separately approved live pilot is ever considered, use a distinct trade-only key with withdrawals/transfers disabled and an IP allowlist. Do not store or paste credentials in source or chat.
7. Require explicit human approval for any live pilot after all gates pass. This document and this code do not authorize a live order.

## Required fault tests

At minimum: malformed/stale contract filters, invalid precision, min/max quantity and notional, timestamp drift, duplicate client IDs, network timeout, rate limit, exchange rejection, ambiguous timeout after exchange acceptance, partial fill, cancel race, stale market data, stop/target failure, risk-limit breach, kill-switch outage and recovery. Every uncertain state must stop new submissions and require reconciliation; never retry an ambiguous create-order request with a new client ID.

## Current decision

`/api/live/readiness` must remain BLOCKED. The paper engine remains the only automated trading mode. A green unit-test run validates local code behavior only; it is not exchange certification and not permission to trade live.
