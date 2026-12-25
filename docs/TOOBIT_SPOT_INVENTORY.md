# Spot per-asset inventory reservations

Reservations are stored in the same persistent SQLite database path used by the Spot engine. `BEGIN IMMEDIATE` serializes competing reservations. A fresh, timezone-aware authenticated exchange available-balance observation is mandatory; stale or future observations fail closed.

RESERVED, SUBMITTED and UNKNOWN balances remain locked across process restarts. UNKNOWN cannot expire automatically. Transitions into RELEASED or CONSUMED require an exchange evidence identifier and are audit logged. This module is a persistence primitive and is not yet wired into a live order-submission route.
