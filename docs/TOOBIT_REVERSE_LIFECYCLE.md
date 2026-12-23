# Toobit reverse-position lifecycle

Status: **real reversal execution is blocked in production.** Toobit's published
`accountLeverage` response has no One-Way/Hedge field, so the position mode
cannot be verified. No HTTP route submits a reversal.

## Components

| Part | Where |
| --- | --- |
| Planner (pure checks) | `app/toobit_reverse_position.py` |
| Position-mode verification | `verify_toobit_position_mode` in `app/toobit_position_mode.py` |
| Durable intent ledger | `app/reverse_execution_ledger.py` |
| Execution, reconciler, startup recovery, TP/SL | `app/reverse_lifecycle.py` |

`execute_reverse_position` is for the SAMER coordinator only and needs
`execution_approved=True`. Nothing calls it yet. Risk-advisor output never
authorizes it.

## Safety rules

- One unresolved reversal per symbol; it also blocks new entries on that symbol.
- The reversal is submitted at most once, and replacement TP/SL at most once.
- A partial open gets full-position TP/SL and stays `PROTECTION_PENDING` until
  the order is terminal. Nothing is cancelled or topped up.
- `PROTECTION_VERIFIED` requires both legs read back from the exchange.
- TP/SL is installed only if `SAMER_TOOBIT_REVERSE_LIFECYCLE_ENABLED=true`
  (default `false`), live trading is enabled and the kill switch is clear.
  Otherwise the reconciler only reads.

## When an intent stays unresolved

`last_reason` on the ledger row says why, and it is logged as a warning.

- `missing_order_id_manual_review`: the submission outcome is unknown. Check the
  symbol on Toobit. The symbol stays blocked until an operator resolves the
  ledger row; there is no API for this.
- Protection reasons: the reversed position may be unprotected. Set TP/SL on
  Toobit by hand at the ledger row's prices with a mark-price trigger. The
  reconciler then verifies them and releases the symbol. It also releases once
  both sides are flat and the reversal order is terminal.
