# Read-only Futures Position Reconciliation

The official Toobit USDT-M API documents signed
`GET /api/v1/futures/positions` as a USER_DATA endpoint. It returns current
position quantities and available-to-close quantities in **contracts**.

This change adds only a strict, pure parser for that response shape. It does
not call Toobit, store account positions, expose account data through the public
web app, place/cancel orders, or connect the local order ledger.

Important invariants:
- Empty position arrays are valid.
- Zero-quantity rows are omitted.
- Duplicate symbol/side rows and malformed numeric values fail closed.
- Available-to-close quantity cannot exceed total position quantity.
- Quantities remain in contracts; conversion to underlying asset quantity
  requires the symbol's current `contractMultiplier` from exchange information.
- This parser is not an exchange reconciliation system and does not certify
  execution readiness.

Before any future integration, add a separately authenticated account-data
boundary, freshness checks, exchangeInfo multiplier validation, persisted
snapshot timestamps, discrepancy handling, and tests for partial fills and
position-mode semantics. Live execution remains blocked.
