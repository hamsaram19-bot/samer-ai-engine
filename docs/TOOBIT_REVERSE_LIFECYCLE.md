# Toobit reverse-position lifecycle

Status: **real reversal execution is blocked in production.** Toobit's published
`accountLeverage` response has no One-Way/Hedge field, so the position mode
cannot be verified. No HTTP route submits a reversal.

## Hard external blocker: position mode

Checked on 2026-12-23 against https://api-docs.toobit.com and Toobit's current separate-isolated guide.
No documented read-only endpoint currently returns the account's position mode. The error-code catalogue distinguishes WHOLE and SEPARATE modes (-3153 and -3152), but error codes are not a mode query.

| Source | What it returns |
| --- | --- |
| `GET /api/v1/futures/accountLeverage` | `symbolId`, `leverage`, `marginType`. The heading mentions position mode, but no response field carries it. |
| `GET /api/v1/futures/positions` | `side` LONG/SHORT, sizes, prices, `marginType`. No mode field in the published schema. |
| WebSocket `outboundContractPositionInfo` | Side, sizes, prices, margin type. No mode. |
| WebSocket `outboundContractAccountInfo` | `T`, `W`, `D`, `B`. No mode. |
| `GET /api/v2/user/query-api`, `GET /api/v1/futures/balance` | Permissions; balances. No mode. |
| Official `toobit-trade-mcp` 1.0.8 and CLI | No mode tool beyond `accountLeverage`. |

`marginType` is cross or isolated margin and must not be used as position mode. Toobit's current separate-isolated guide says separate positions are supported for standard Futures, Lite Futures and Futures Demo; it excludes USDC Futures and Lead Trading. Thus separate mode is a live compatibility concern, not merely a historical demo rollout. The error codes identify WHOLE versus SEPARATE position handling, but Toobit does not document these as equivalent to One-Way versus Hedge. The parser therefore deliberately does not map `positionType=WHOLE` or `positionType=SEPARATE` to either mode; regression tests require both to remain `UNKNOWN`. The public `accountLeverage` example does not include `positionType` anyway. Observed LONG and SHORT rows also do not identify the mode: Separate Isolated can create independent positions and the API does not expose a documented One-Way/Hedge flag. The parser now requires an explicit One-Way/Hedge field and treats even simultaneous opposite-side positions as `UNKNOWN`. Mode stays `UNKNOWN` unless Toobit documents an explicit One-Way/Hedge field or confirms the semantic mapping in writing. Do not infer it from missing fields, single-sided positions or sample data.

## Deterministic two-stage alternative under investigation

The current one-click `reversePosition` route has no caller-supplied client
order ID. The official API also documents ordinary futures orders with
`newClientOrderId`, and `GET /api/v1/futures/order` can query by
`origClientOrderId`. The repository already has a V1 market-close adapter
(`create_close_order_v1`) with a caller ID and matching readback
(`get_close_order_v1`), plus an opening adapter that requires
`newClientOrderId` and an order lookup by that ID.

This makes a separately staged close-then-open workflow technically feasible
to investigate. The documented V1 new-order response returns both `orderId` and
`clientOrderId`; its lookup accepts either `orderId` or `origClientOrderId`.
The V1 market-order convention is `type=LIMIT` plus `priceType=MARKET`.
The V2 opening-order API also supports `newClientOrderId` and lookup by
`origClientOrderId`. Its attached TP/SL orders receive separate IDs and are not
linked back to the opening order in the response; Toobit warns that concurrent
openings on the same symbol/direction can make their mapping ambiguous. Any
staged design must serialize openings and require unique readback of both
protection legs for the exact position quantity.
References: [Toobit USDT-M Account/Trades API](https://api-docs.toobit.com/api/usdt-m-account-and-trading.html),
[Separate Isolated Margin guide](https://www.toobit.com/en-US/support/toobit-separate-isolated-margin-guide).

Implementation outline:
1. Persist and atomically claim a unique close-stage client ID.
2. Submit exactly one market close; after any uncertain response, reconcile
   only by that client ID and fresh position reads. Never retry.
3. Do not start the open stage until the close order is terminal and the old
   position is independently verified flat.
4. Persist and atomically claim a distinct open-stage client ID.
5. Submit exactly one opposite-side market open with attached TP/SL where the
   API accepts them; reconcile by client ID and verify full fill/position and
   both protection legs before release.

This alternative is **not implemented or enabled**. It needs a durable
per-stage ledger with crash-safe atomic claims, explicit close/open states,
partial-fill handling, restart recovery, and regression tests. It also creates
a deliberate flat-position interval between close and open, and margin/market
conditions can still prevent the opening order. The existing one-click route
therefore remains blocked; do not treat client-ID support on ordinary orders
as permission to bypass the position-mode gate or as proof of a safe reversal.

## Coordinator flow

The live scan in `app/main.py` passes its candidates to
`coordinate_reverse_candidates`. These already passed the market-confirmation
gate. Only a signal opposite to an open position on the same symbol is handled.
The ordinary live-entry selector blocks every candidate for a symbol with any
positive open position, regardless of candidate direction; unknown position-side
snapshots also block that symbol. Only the dedicated, separately gated reverse
coordinator can transition an open position to the opposite side.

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

Market-evidence freshness:

- Closed-candle age is measured from candle close, not candle open. Each
  timeframe is allowed its own interval plus a bounded 30-second publication
  grace (5m: 5m30s; 15m: 15m30s; 1h: 1h30m). Future-dated, incomplete,
  discontinuous or older-than-window observations are rejected.
- This permits normal evaluation throughout the candle interval instead of
  requiring all timeframes to align during a narrow window at the top of an hour.
- Regression tests cover near-hour-boundary acceptance and stale 1h rejection.

Remaining operational limits:

- This branch has automated regression coverage, but has not been merged or
  deployed to production. Production remains on `main`.
- Account position mode remains UNKNOWN until Toobit provides an authoritative
  documented field or written confirmation. Reverse execution therefore stays
  blocked even if the market signal is otherwise confirmed.
- Position-mode detection never infers Hedge from simultaneous LONG and SHORT rows; only explicit documented mode evidence is accepted. The normal entry selector blocks both same-side and opposite-side candidates
  for any symbol with a positive open position. Unknown-side snapshots fail
  closed. The dedicated reverse coordinator is the only permitted transition
  path, and it remains off by default.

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
blocks a symbol. It reads the local ledger only and changes nothing. For a
ready, unsubmitted intent it also returns the exact `approval_phrase`, bound
to symbol, old/new side, contract quantity and closed-candle evidence fingerprint.

To approve one specific reversal, after independently reviewing that intent:

1. Send `POST /api/private/toobit/reverse/intents/{intent_id}/approve` with the
   same internal bearer and JSON body `{"confirmation":"<exact approval_phrase>"}`.
2. The endpoint stores a one-time approval valid for five minutes. It does not
   call Toobit, submit an order, change a position, or open/close anything.
3. A later live scan must still reproduce the exact evidence fingerprint and
   pass fresh position, open-order, margin, protection, account-mode and kill
   switch checks. Only then can the durable approval be consumed once.
4. If the evidence changes, the unsubmitted plan is superseded and its approval
   is invalidated. If approval expires, startup recovery cancels the unsubmitted
   intent. A consumed or ambiguous approval can never be reused.

The approval endpoint is not a release route and cannot clear an ambiguous
intent. Approval is rejected until the exact replacement TP and SL plan is
durably stored. Account mode UNKNOWN remains a hard block, so this approval
flow alone cannot enable a real reversal.

For an intent with no exchange order ID:

1. Turn the kill switch on, so SAMER writes nothing while you work.
2. On Toobit, check the symbol's positions, open orders, order history and
   TP/SL orders around the intent's `created_at`.
3. If a position is open without TP/SL, set both by hand with a mark-price
   trigger, using the intent's `stop_price` and `take_profit_price` if they
   still bracket the mark price.
4. Record what you found. Do not edit the database.

The documented `POST /api/v1/futures/reversePosition` response contains the
opening `orderId`, but the request has no caller-supplied client order ID.
The history-orders endpoint can return candidate orders, but without an
exchange-issued order ID from the lost response there is no deterministic
correlation to this intent. A matching symbol, side, quantity and time window
is not sufficient proof because a manual or other client order could coincide,
and an empty history does not prove that a late order cannot still appear.
There is no release action. Keep the symbol blocked until a reviewed
reconciliation process proves the outcome. Nothing releases it automatically.


## Staged-ledger implementation checkpoint (2026-12-23)

A standalone SQLite foundation now exists in `app/staged_reverse_execution_ledger.py`,
with mock-only tests in `tests/test_staged_reverse_execution_ledger.py`. It
implements immutable per-stage request identity, unique client order IDs,
atomic one-shot submission claims, ambiguous-outcome reconciliation without
resubmission, terminal-fill gating, fresh flat-position evidence before an
opposite-side open stage, exact close-fill/open-quantity matching, and exact
quantity plus distinct stop/TP IDs before the ledger reports completion.

This is a **ledger foundation only**. It is not yet wired into the production
coordinator or startup recovery worker. The new V2 order lookup and existing V1
close lookup are transport primitives only; no staged order is submitted by
the coordinator yet. It must not be interpreted as an enabled staged reversal.
Before any live use, integration must add signed client-ID order lookup for
both stages, fresh position/order/protection readbacks, restart recovery,
partial-close handling, protection installation and effective-order
verification, per-symbol serialization, and full mock regression coverage.
All execution flags remain disabled and account mode remains UNKNOWN.
