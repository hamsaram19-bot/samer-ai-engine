# Independent Toobit Spot order ledger

The Spot ledger is separate from the Futures order lifecycle and uses the configured
persistent SQLite database path passed explicitly by its caller. It adds only
`samer_spot_order_intents` and `samer_spot_fills` tables.

## Guarantees
- Immutable idempotency payloads and unique client/exchange order identifiers.
- Durable state machine: INTENT → SUBMITTING → UNKNOWN/OPEN/PARTIALLY_FILLED/FILLED/CANCELED/REJECTED.
- An UNKNOWN write is quarantined: it cannot be resubmitted until an exchange read reconciles it.
- Cumulative executed quantity is monotonic and cannot exceed the order quantity.
- Terminal states are immutable.
- Fills are deduplicated by exchange trade ID and must link to the exact client ID, exchange order ID, symbol and side.
- Each fill retains commission amount and commission asset so later accounting can calculate net proceeds in the correct asset.

## Safety boundary
This is persistence/reconciliation logic only. It does not submit, cancel, amend, reserve balance,
or claim exchange-side protection. It must be integrated with authenticated read-after-write
reconciliation and an independent Spot execution release gate before any live order transport.
