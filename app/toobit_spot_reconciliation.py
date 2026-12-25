"""Exact-match reconciliation of Toobit Spot order and trade snapshots.

Only authenticated exchange snapshots may be passed here. No fuzzy symbol/time
matching is performed. Unmatched or ambiguous records remain untouched.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from app.toobit_spot_ledger import SQLiteSpotOrderLedger, SpotLedgerError


class SpotReconciliationError(RuntimeError):
    pass


_STATUS = {
    "NEW": "OPEN",
    "PARTIALLY_FILLED": "PARTIALLY_FILLED",
    "FILLED": "FILLED",
    "CANCELED": "CANCELED",
    "REJECTED": "REJECTED",
    "EXPIRED": "EXPIRED",
}


def _decimal(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise SpotReconciliationError(f"invalid_exchange_{field}") from None
    if not result.is_finite() or result < 0:
        raise SpotReconciliationError(f"invalid_exchange_{field}")
    return result


def reconcile_exact_order(ledger: SQLiteSpotOrderLedger, idempotency_key: str,
                          order: dict[str, Any], trades: list[dict[str, Any]]) -> dict[str, Any]:
    local = ledger.get_order(idempotency_key)
    if local is None:
        raise SpotReconciliationError("local_spot_order_not_found")
    if not isinstance(order, dict) or not isinstance(trades, list):
        raise SpotReconciliationError("invalid_exchange_snapshot")
    # Require both exchange identifiers to match the locally persisted intent.
    if str(order.get("clientOrderId", "")) != local.client_order_id:
        raise SpotReconciliationError("exchange_client_order_id_mismatch")
    exchange_order_id = str(order.get("orderId", ""))
    if not exchange_order_id:
        raise SpotReconciliationError("exchange_order_id_missing")
    if str(order.get("symbol", "")).upper() != local.symbol:
        raise SpotReconciliationError("exchange_symbol_mismatch")
    if str(order.get("side", "")).upper() != local.side:
        raise SpotReconciliationError("exchange_side_mismatch")
    mapped = _STATUS.get(str(order.get("status", "")).upper())
    if mapped is None:
        raise SpotReconciliationError("unsupported_exchange_order_status")
    executed = _decimal(order.get("executedQty", "0"), "executed_quantity")
    # Never allow one unrelated fill to be attached to a valid-looking order.
    accepted = 0
    ignored = 0
    for trade in trades:
        if not isinstance(trade, dict):
            ignored += 1
            continue
        trade_side = "BUY" if trade.get("isBuyer") is True else "SELL" if trade.get("isBuyer") is False else ""
        if (str(trade.get("orderId", "")) != exchange_order_id
                or str(trade.get("symbol", "")).upper() != local.symbol
                or trade_side != local.side):
            ignored += 1
            continue
        qty = _decimal(trade.get("qty"), "trade_quantity")
        price = _decimal(trade.get("price"), "trade_price")
        commission = _decimal(trade.get("commission", "0"), "trade_commission")
        trade_id = str(trade.get("id", ""))
        commission_asset = str(trade.get("commissionAsset", "")).upper()
        if not trade_id or not commission_asset or qty <= 0 or price <= 0:
            raise SpotReconciliationError("incomplete_exact_trade_record")
        try:
            inserted = ledger.record_fill(
                exchange_trade_id=trade_id,
                exchange_order_id=exchange_order_id,
                client_order_id=local.client_order_id,
                symbol=local.symbol,
                side=local.side,
                quantity=qty,
                price=price,
                quote_quantity=qty * price,
                commission=commission,
                commission_asset=commission_asset,
                trade_time=str(trade.get("time", "")) or None,
            )
        except SpotLedgerError as exc:
            raise SpotReconciliationError(str(exc)) from None
        accepted += int(inserted)
    try:
        updated = ledger.record_exchange_update(
            idempotency_key=idempotency_key,
            state=mapped,
            exchange_order_id=exchange_order_id,
            executed_quantity=executed,
        )
    except SpotLedgerError as exc:
        raise SpotReconciliationError(str(exc)) from None
    fills = ledger.list_fills(exchange_order_id)
    fill_qty = sum((_decimal(row["quantity"], "stored_fill_quantity") for row in fills), Decimal("0"))
    # A trade-list page may be incomplete. Never mark lifecycle accounting complete
    # unless the exact trade quantities reconcile to the order's cumulative fill.
    fills_complete = fill_qty == executed
    return {
        "state": updated.state,
        "exchange_order_id": exchange_order_id,
        "executed_quantity": str(executed),
        "new_fills_recorded": accepted,
        "unmatched_trade_rows": ignored,
        "recorded_fill_quantity": str(fill_qty),
        "fills_complete": fills_complete,
        "accounting_complete": False,
        "accounting_note": "commission_asset_conversion_and_fifo_cost_basis_not_yet_integrated",
    }
