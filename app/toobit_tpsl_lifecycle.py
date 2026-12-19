"""Fail-closed validation of Toobit V2 effective attached stop-loss records.

This module only validates exchange response data; it does not submit orders.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping


class ProtectionVerificationError(ValueError):
    """The exchange response does not prove the required stop-loss is active."""


def _decimal(value: Any) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ProtectionVerificationError("invalid_protection_numeric_field")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ProtectionVerificationError("invalid_protection_numeric_field") from None
    if not result.is_finite() or result <= 0:
        raise ProtectionVerificationError("invalid_protection_numeric_field")
    return result


def verify_effective_stop_loss(
    payload: Mapping[str, Any],
    *,
    symbol: str,
    client_order_id: str,
    position_side: str,
    close_side: str,
    quantity: Any,
    stop_price: Any,
    trigger_by: str,
) -> dict[str, str]:
    """Return a sanitized verified stop record or fail closed.

    The record must be an active ORDER_NEW STOP_LOSS for the exact symbol,
    client order, position side, close side, quantity, trigger and stop price.
    """
    if not isinstance(payload, Mapping) or payload.get("code") not in (None, 0, "0", "SUCCESS", 200, "200"):
        raise ProtectionVerificationError("unexpected_tpsl_response")
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise ProtectionVerificationError("unexpected_tpsl_data")
    expected_qty = _decimal(quantity)
    expected_stop = _decimal(stop_price)
    matches = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise ProtectionVerificationError("invalid_tpsl_row")
        if str(row.get("clientOrderId", "")) != client_order_id:
            continue
        if str(row.get("stopOrderType", "")).upper() != "STOP_LOSS":
            continue
        matches.append(row)
    if len(matches) != 1:
        raise ProtectionVerificationError("effective_stop_loss_missing_or_ambiguous")
    row = matches[0]
    exact = (
        str(row.get("status", "")).upper() == "ORDER_NEW"
        and str(row.get("symbol", "")).upper() == symbol.upper()
        and str(row.get("positionSide", "")).upper() == position_side.upper()
        and str(row.get("side", "")).upper() == close_side.upper()
        and str(row.get("triggerBy", "")).upper() == trigger_by.upper()
        and _decimal(row.get("origQty")) == expected_qty
        and _decimal(row.get("stopPrice")) == expected_stop
    )
    if not exact:
        raise ProtectionVerificationError("effective_stop_loss_mismatch")
    return {
        "client_order_id": client_order_id,
        "symbol": symbol.upper(),
        "position_side": position_side.upper(),
        "close_side": close_side.upper(),
        "quantity": str(expected_qty),
        "stop_price": str(expected_stop),
        "trigger_by": trigger_by.upper(),
        "status": "ORDER_NEW",
        "verified": "true",
    }


async def verify_effective_stop_loss_from_exchange(
    client: Any,
    *,
    symbol: str,
    client_order_id: str,
    position_side: str,
    close_side: str,
    quantity: Any,
    stop_price: Any,
    trigger_by: str,
) -> dict[str, str]:
    """Fetch Toobit V2 open algo orders and verify the exact active stop.

    This performs a signed read only. It never submits, cancels, or amends an
    exchange order. Any transport, schema, or matching failure raises and
    therefore cannot mark a position as protected.
    """
    payload = await client.list_open_algo_orders(symbol=symbol)
    return verify_effective_stop_loss(
        payload,
        symbol=symbol,
        client_order_id=client_order_id,
        position_side=position_side,
        close_side=close_side,
        quantity=quantity,
        stop_price=stop_price,
        trigger_by=trigger_by,
    )
