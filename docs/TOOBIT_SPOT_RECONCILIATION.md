# Toobit Spot reconciliation

Authenticated read-only reconciliation uses Toobit's documented endpoints:
- `GET /api/v1/spot/order` with `origClientOrderId` to resolve one known client order ID.
- `GET /api/v1/account/trades` with the exact symbol and bounded time window to retrieve fills.
- Toobit trade rows expose trade ID, order ID, symbol, side flag, quantity, price, commission and commission asset.

The reconciler requires exact clientOrderId, orderId, symbol and side matches. It deduplicates fills by exchange trade ID. It reports whether summed exact fill quantity equals the order's cumulative executed quantity. A partial page or mismatch is not treated as complete accounting. It never submits, cancels or amends an order.

Fee conversion and FIFO cost basis remain a separate accounting stage; the reconciler explicitly reports accounting_complete=false.


## Managed position risk integration

The exact-fill reconciler and private `/api/private/toobit/spot/reconcile/{idempotency_key}` route support an explicit opt-in managed-position ledger. Pass `managed_position_id`, `base_asset`, and `quote_asset`; BUY reconciliation additionally requires `stop_loss_price` and `take_profit_price`. SELL reconciliation uses the already stored managed position protection. Only fills that pass the existing exact order/trade identity checks are forwarded to the durable position-risk ledger.

- BUY fills update weighted-average entry and net acquired base quantity.
- SELL fills reduce the same managed position; base-asset commissions are included in consumed base quantity.
- Quote-asset and base-asset commissions are translated into per-fill fee basis points for stop-risk estimation. Third-asset fees fail closed until an explicit conversion rate is supplied.
- Replayed exchange trade IDs remain idempotent in both ledgers.
- The reconciler does not infer a strategy position or protection prices and does not submit, amend, or cancel exchange orders.

FIFO realized-PnL accounting remains a separate stage and `accounting_complete` remains false until the fee-conversion and cost-basis pipeline completes.
