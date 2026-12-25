"""Exact-match Toobit Spot order/trade reconciliation."""
from decimal import Decimal, InvalidOperation
from typing import Any

from app.toobit_spot_ledger import SQLiteSpotOrderLedger, SpotLedgerError
from app.toobit_spot_position_risk import SQLiteSpotPositionRisk, SpotPositionRiskError


class SpotReconciliationError(RuntimeError):
    pass


_STATUS = {
    "NEW": "OPEN", "PARTIALLY_FILLED": "PARTIALLY_FILLED", "FILLED": "FILLED",
    "CANCELED": "CANCELED", "REJECTED": "REJECTED", "EXPIRED": "EXPIRED",
}


def _decimal(value, field):
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise SpotReconciliationError("invalid_exchange_" + field) from None
    if not d.is_finite() or d < 0:
        raise SpotReconciliationError("invalid_exchange_" + field)
    return d


def reconcile_exact_order(
    ledger: SQLiteSpotOrderLedger,
    idempotency_key: str,
    order: dict[str, Any],
    trades: list[dict[str, Any]],
    *,
    managed_position_risk: SQLiteSpotPositionRisk | None = None,
    managed_position_id: str | None = None,
    base_asset: str | None = None,
    quote_asset: str | None = None,
    stop_loss_price: Any | None = None,
    take_profit_price: Any | None = None,
) -> dict[str, Any]:
    """Reconcile exact order/fills and optionally update a strategy-managed long Spot position.

    Managed-position accounting is opt-in. The caller must explicitly supply the
    managed position ledger, position identity, asset pair and protection prices.
    No exchange order is submitted, amended, or canceled here.
    """
    managed = managed_position_risk is not None
    if managed and not all((managed_position_id, base_asset, quote_asset)):
        raise SpotReconciliationError("managed_spot_position_identity_and_assets_required")
    local_preview = ledger.get_order(idempotency_key)
    if managed and local_preview is not None and local_preview.side == "BUY":
        if stop_loss_price is None or take_profit_price is None:
            raise SpotReconciliationError("managed_spot_protection_prices_required")

    local = ledger.get_order(idempotency_key)
    if local is None:
        raise SpotReconciliationError("local_spot_order_not_found")
    if not isinstance(order, dict) or not isinstance(trades, list):
        raise SpotReconciliationError("invalid_exchange_snapshot")
    if str(order.get("clientOrderId", "")) != local.client_order_id:
        raise SpotReconciliationError("exchange_client_order_id_mismatch")
    oid = str(order.get("orderId", ""))
    if not oid:
        raise SpotReconciliationError("exchange_order_id_missing")
    if str(order.get("symbol", "")).upper() != local.symbol:
        raise SpotReconciliationError("exchange_symbol_mismatch")
    if str(order.get("side", "")).upper() != local.side:
        raise SpotReconciliationError("exchange_side_mismatch")
    state = _STATUS.get(str(order.get("status", "")).upper())
    if state is None:
        raise SpotReconciliationError("unsupported_exchange_order_status")
    executed = _decimal(order.get("executedQty", "0"), "executed_quantity")
    if executed > Decimal(local.quantity):
        raise SpotReconciliationError("exchange_cumulative_quantity_exceeds_order")
    try:
        updated = ledger.record_exchange_update(
            idempotency_key=idempotency_key, state=state,
            exchange_order_id=oid, executed_quantity=executed,
        )
    except SpotLedgerError as e:
        raise SpotReconciliationError(str(e)) from None

    accepted = ignored = managed_updates = 0
    managed_fill_risk: list[dict[str, Any]] = []
    base = str(base_asset or "").upper()
    quote = str(quote_asset or "").upper()
    for t in trades:
        if not isinstance(t, dict):
            ignored += 1
            continue
        side = "BUY" if t.get("isBuyer") is True else "SELL" if t.get("isBuyer") is False else ""
        if (str(t.get("orderId", "")) != oid
                or str(t.get("symbol", "")).upper() != local.symbol
                or side != local.side):
            ignored += 1
            continue
        qty = _decimal(t.get("qty"), "trade_quantity")
        price = _decimal(t.get("price"), "trade_price")
        fee = _decimal(t.get("commission", "0"), "trade_commission")
        tid = str(t.get("id", ""))
        asset = str(t.get("commissionAsset", "")).upper()
        if not tid or not asset or qty <= 0 or price <= 0:
            raise SpotReconciliationError("incomplete_exact_trade_record")
        try:
            inserted = ledger.record_fill(
                exchange_trade_id=tid, exchange_order_id=oid,
                client_order_id=local.client_order_id, symbol=local.symbol,
                side=local.side, quantity=qty, price=price,
                quote_quantity=qty * price, commission=fee,
                commission_asset=asset, trade_time=str(t.get("time", "")) or None,
            )
        except SpotLedgerError as e:
            raise SpotReconciliationError(str(e)) from None
        accepted += int(inserted)

        if managed:
            if asset not in {base, quote}:
                raise SpotReconciliationError("managed_spot_third_asset_fee_conversion_required")
            if side == "BUY":
                net_qty = qty - fee if asset == base else qty
                if net_qty <= 0:
                    raise SpotReconciliationError("managed_spot_base_fee_consumes_buy_fill")
                fee_quote = fee * price if asset == base else fee
                fee_bps = fee_quote / (qty * price) * Decimal("10000")
                try:
                    result = managed_position_risk.record_open_fill(
                        position_id=str(managed_position_id),
                        exchange_order_id=oid, exchange_trade_id=tid,
                        symbol=local.symbol, base_asset=base, quote_asset=quote,
                        quantity=net_qty, price=price,
                        stop_loss_price=stop_loss_price,
                        take_profit_price=take_profit_price,
                        fee_bps_per_side=fee_bps,
                    )
                except SpotPositionRiskError as e:
                    raise SpotReconciliationError(str(e)) from None
            else:
                consumed_qty = qty + fee if asset == base else qty
                fee_quote = fee * price if asset == base else fee
                fee_bps = fee_quote / (qty * price) * Decimal("10000")
                try:
                    result = managed_position_risk.record_close_fill(
                        position_id=str(managed_position_id),
                        exchange_order_id=oid, exchange_trade_id=tid,
                        quantity=consumed_qty, price=price,
                        fee_bps_per_side=fee_bps,
                    )
                except SpotPositionRiskError as e:
                    raise SpotReconciliationError(str(e)) from None
            managed_updates += int(result["recorded"])
            managed_fill_risk.append({
                "exchange_trade_id": tid, "recorded": result["recorded"],
                "position_state": result["position"]["state"] if result["position"] else None,
            })

    fills = ledger.list_fills(oid)
    total = sum((_decimal(x["quantity"], "stored_fill_quantity") for x in fills), Decimal("0"))
    return {
        "state": updated.state, "exchange_order_id": oid,
        "executed_quantity": str(executed), "new_fills_recorded": accepted,
        "unmatched_trade_rows": ignored, "recorded_fill_quantity": str(total),
        "fills_complete": total == executed,
        "managed_position_updates": managed_updates,
        "managed_position_fill_evidence": managed_fill_risk,
        "accounting_complete": False,
        "accounting_note": "commission_asset_conversion_and_fifo_cost_basis_not_yet_integrated",
    }
