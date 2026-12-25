# Spot inventory and reservation ledger

This module uses the same explicitly configured file-backed SQLite database as the Spot order ledger, but creates separate `samer_spot_balance_reservations` storage. It does not modify Futures tables.

- Reservations are per asset (USDT quote spend for buys, base-asset quantity for sells).
- Every new reservation requires an authenticated exchange available-balance observation and timezone-aware observation timestamp.
- Stale or future-dated balance observations fail closed.
- SQLite `BEGIN IMMEDIATE` serializes concurrent reservation attempts; active reservations are subtracted before a new reservation is accepted.
- Reservation keys and client order IDs are unique and idempotent.
- RESERVED, SUBMITTED and UNKNOWN amounts remain locked. UNKNOWN is deliberately not auto-expired after restart or timeout.
- Only a reconciler with exchange evidence should transition a reservation to RELEASED or CONSUMED.

Important integration contract: call this after the authenticated Toobit balance read and before any future order transport. The exchange observation must be fresh. For BUY reserve quote asset; for SELL reserve base asset plus any applicable fee buffer calculated by the risk policy. Never treat a local reservation as an exchange-side hold.