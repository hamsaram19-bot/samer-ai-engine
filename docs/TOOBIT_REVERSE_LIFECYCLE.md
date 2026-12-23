# Toobit reverse-position lifecycle

Status: **real reversal execution is blocked in production.** Toobit's published
`accountLeverage` response has no One-Way/Hedge field, so the position mode
cannot be verified. No HTTP route submits a reversal.

## Hard external blocker: position mode

Checked on 2026-12-23 against https://api-docs.toobit.com (English and Chinese).
No read-only endpoint or field reports One-Way or Hedge mode.

| Source | What it returns |
| --- | --- |
| `GET /api/v1/futures/accountLeverage` | `symbolId`, `leverage`, `marginType`. The heading mentions position mode, but no response field carries it. |
| `GET /api/v1/futures/positions` | `side` LONG/SHORT, sizes, prices, `marginType`. No mode. |
| WebSocket `outboundContractPositionInfo` | Side, sizes, prices, margin type. No mode. |
| WebSocket `outboundContractAccountInfo` | `T`, `W`, `D`, `B`. No mode. |
| `GET /api/v2/user/query-api`, `GET /api/v1/futures/balance` | Permissions; balances. No mode. |
| Official `toobit-trade-mcp` 1.0.8 and CLI | No mode tool beyond `accountLeverage`. |

`marginType` is cross or isolated margin. The WebSocket `planExecutionReport`
note on `openOrderId`, and error codes -3151 to -3153, mention split and merged
position modes. That is not One-Way or Hedge, and no endpoint reads it either.
Mode stays `UNKNOWN`. Do not infer it from missing fields, single-sided
positions or sample data. Unblocking needs a documented field or a written
answer from Toobit support, followed by a reviewed code change.

## Coordinator flow

The live scan in `app/main.py` passes its candidates to
`coordinate_reverse_candidates`. These already passed the market-confirmation
gate. Only a signal opposite to an open position on the same symbol is handled.

1. Coordinator gate and internal authorization. If either fails, nothing is read.
2. Closed-candle reversal evidence must be `CONFIRMED` in the signal's direction.
3. The normal live preflight must pass and allow at least the position's size.
   It also supplies the replacement TP/SL prices.
4. Position mode must be verified as One-Way. Today it never is.
5. Fresh position, open-order and TP/SL reads go through the planner.
6. If any execution gate is closed, the result is `PLANNED_ONLY` and is logged.
7. Otherwise `execute_reverse_position` runs, with one intent per symbol, side
   and 15-minute window. It checks the kill switch again after its reads.

The step can only narrow SAMER's decision. After a reversal write, that symbol
is dropped from the same scan's normal entries.

| Gate (all default off or closed) | Effect |
| --- | --- |
| `SAMER_TOOBIT_REVERSE_COORDINATOR_ENABLED` | Read-only planning |
| `SAMER_TOOBIT_REVERSE_EXECUTION_ENABLED` | Lets a ready plan reach the executor |
| `SAMER_TOOBIT_REVERSE_LIFECYCLE_ENABLED` | Allows lifecycle writes |
| `SAMER_TOOBIT_ADAPTIVE_PROFIT_PROTECTION_ENABLED` | Required to execute |
| `SAMER_LIVE_TRADING_ENABLED`, release gates, kill switch | Required to execute |

Known limits:

- Evidence age is measured from candle close (5m: 45 s, 15m: 120 s, 1h: 300 s),
  so all three are fresh only in about the first 45 seconds of each hour. With a
  60-second scan, reversals will rarely be evaluated. Changing the limits needs
  an owner decision.
- The coordinator does not change normal entries. With a LONG open, the normal
  path can still submit a SHORT entry, because it only skips the same side.

## Components

| Part | Where |
| --- | --- |
| Planner (pure checks) | `app/toobit_reverse_position.py` |
| Position-mode verification | `verify_toobit_position_mode` in `app/toobit_position_mode.py` |
| Durable intent ledger | `app/reverse_execution_ledger.py` |
| Main-scan coordinator step and gates | `app/reverse_coordinator.py` |
| Execution, reconciler, startup recovery, TP/SL | `app/reverse_lifecycle.py` |

`execute_reverse_position` is called only by `app/reverse_coordinator.py`. Risk
advisor output never authorizes it.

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

- `missing_order_id_manual_review`: the submission outcome is unknown. Follow
  the procedure below. The symbol stays blocked.
- Protection reasons: the reversed position may be unprotected. Set TP/SL on
  Toobit by hand at the ledger row's prices with a mark-price trigger. The
  reconciler then verifies them and releases the symbol. It also releases once
  both sides are flat and the reversal order is terminal.

## Operator actions

`GET /api/private/toobit/reverse/intents` with
`Authorization: Bearer $SAMER_INTERNAL_API_TOKEN` lists every intent that still
blocks a symbol. It reads the local ledger only and changes nothing.

For an intent with no exchange order ID:

1. Turn the kill switch on, so SAMER writes nothing while you work.
2. On Toobit, check the symbol's positions, open orders, order history and
   TP/SL orders around the intent's `created_at`.
3. If a position is open without TP/SL, set both by hand with a mark-price
   trigger, using the intent's `stop_price` and `take_profit_price` if they
   still bracket the mark price.
4. Record what you found. Do not edit the database.

There is no release action. Toobit's reverse request has no client order ID, so
a lost response cannot be tied to an order, and an empty history does not prove
that a late order cannot still appear. Releasing such a symbol needs a reviewed
code change. Nothing releases it automatically.
