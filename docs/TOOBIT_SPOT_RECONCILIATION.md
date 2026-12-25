# Toobit Spot reconciliation

Authenticated read-only reconciliation uses Toobit's documented endpoints:
- `GET /api/v1/spot/order` with `origClientOrderId` to resolve one known client order ID.
- `GET /api/v1/account/trades` with the exact symbol and bounded time window to retrieve fills.
- Toobit trade rows expose trade ID, order ID, symbol, side flag, quantity, price, commission and commission asset.

The reconciler requires exact clientOrderId, orderId, symbol and side matches. It deduplicates fills by exchange trade ID. It reports whether summed exact fill quantity equals the order's cumulative executed quantity. A partial page or mismatch is not treated as complete accounting. It never submits, cancels or amends an order.

Fee conversion and FIFO cost basis remain a separate accounting stage; the reconciler explicitly reports accounting_complete=false.
