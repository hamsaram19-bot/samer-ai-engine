# Isolated SQLite order ledger

## Scope

`app/order_ledger.py` adds a durable SQLite-backed version of the local order
reconciliation model. It is an isolated persistence component for deterministic
testing and future review only.

- It requires an explicit database path and rejects `:memory:`.
- It creates only the `samer_order_ledger` table and its exchange-ID uniqueness
  index in the database file explicitly supplied by the caller.
- It does not open, migrate, or write to the paper-trading database.
- It has no network client, exchange credentials, order submission, cancellation
  transport, or live execution integration.
- It is not connected to the production application or paper worker.

## Guarantees tested

- Order state survives closing and reopening the ledger.
- Duplicate client IDs are idempotent for the same immutable intent, including concurrent registrations from separate ledger instances.
- Conflicting intents and duplicate exchange order IDs are rejected.
- State transitions are serialized with SQLite `BEGIN IMMEDIATE`.
- Cumulative executed quantity cannot regress.
- Cancellation intent and partial-fill state survive restart and unknown-state
  reconciliation.
- Terminal states remain immutable.

## Not certified

This component is not a production exchange ledger. It has not been tested
against Toobit event delivery, multiple production replicas, backup/restore
procedures, or an independent kill switch. It must not be wired to live order
transport without a separate reviewed release and explicit safety certification.
