"""Validate Toobit V2 active attached take-profit and stop-loss records using native fields.

Toobit assigns TP/SL orders their own orderId/clientOrderId; they do not
inherit the opening order's newClientOrderId. Match the exchange stop by its
documented position and protection fields, and reject non-unique matches.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping


class ProtectionVerificationError(ValueError):
    """The exchange response does not prove the required TP/SL protection is active."""


def _trigger_by(row: Mapping[str, Any]) -> str:
    """Normalize Toobit triggerBy, including its omitted-field default."""
    return str(row.get("triggerBy") or "CONTRACT_PRICE").upper()


def _decimal(value: Any, *, allow_zero: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ProtectionVerificationError("invalid_protection_numeric_field")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ProtectionVerificationError("invalid_protection_numeric_field") from None
    if not result.is_finite() or result < 0 or (not allow_zero and result == 0):
        raise ProtectionVerificationError("invalid_protection_numeric_field")
    return result


def verify_position_available_for_full_protection(
    payload: Mapping[str, Any],
    *,
    symbol: str,
    position_side: str,
    quantity: Any,
) -> Decimal:
    """Require one exact live position snapshot with its full quantity available."""
    if not isinstance(payload, Mapping) or payload.get("code") not in (None, 0, "0", "SUCCESS", 200, "200"):
        raise ProtectionVerificationError("unexpected_position_response")
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise ProtectionVerificationError("unexpected_position_data")
    matches = [
        row for row in rows
        if isinstance(row, Mapping)
        and str(row.get("symbol", "")).upper() == symbol.upper()
        and str(row.get("side", "")).upper() == position_side.upper()
    ]
    if len(matches) != 1:
        raise ProtectionVerificationError("open_position_missing_or_ambiguous")
    expected = _decimal(quantity)
    actual = _decimal(matches[0].get("position"))
    available = _decimal(matches[0].get("available"), allow_zero=True)
    if actual != expected:
        raise ProtectionVerificationError("position_quantity_changed")
    if available != expected:
        raise ProtectionVerificationError("position_not_fully_available")
    return available


def verify_effective_stop_loss(
    payload: Mapping[str, Any],
    *,
    symbol: str,
    position_side: str,
    close_side: str,
    quantity: Any,
    stop_price: Any,
    trigger_by: str,
    available_quantity: Any | None = None,
) -> dict[str, str]:
    """Verify one unique active Toobit stop matching the requested protection.

    Toobit represents a full-position close stop with origQty=0. Accept that
    exchange-native form only when the position's entire quantity is available
    to close; otherwise it cannot prove full protection of the current position.
    """
    if not isinstance(payload, Mapping) or payload.get("code") not in (None, 0, "0", "SUCCESS", 200, "200"):
        raise ProtectionVerificationError("unexpected_tpsl_response")
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise ProtectionVerificationError("unexpected_tpsl_data")
    expected_qty = _decimal(quantity)
    expected_stop = _decimal(stop_price)
    available_matches = (
        available_quantity is None
        or _decimal(available_quantity, allow_zero=True) == expected_qty
    )
    matches = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise ProtectionVerificationError("invalid_tpsl_row")
        if str(row.get("stopOrderType", "")).upper() != "STOP_LOSS":
            continue
        if (
            str(row.get("status", "")).upper() == "ORDER_NEW"
            and str(row.get("symbol", "")).upper() == symbol.upper()
            and str(row.get("positionSide", "")).upper() == position_side.upper()
            and str(row.get("side", "")).upper() == close_side.upper()
            and _trigger_by(row) == trigger_by.upper()
            and available_matches
            and (
                _decimal(row.get("origQty"), allow_zero=True) == expected_qty
                or (
                    _decimal(row.get("origQty"), allow_zero=True) == 0
                    and available_quantity is not None
                    and _decimal(available_quantity) == expected_qty
                )
            )
            and _decimal(row.get("stopPrice")) == expected_stop
        ):
            matches.append(row)
    if len(matches) != 1:
        reason = "effective_stop_loss_missing" if not matches else "effective_stop_loss_ambiguous"
        raise ProtectionVerificationError(reason)
    row = matches[0]
    order_id = str(row.get("orderId") or "").strip()
    client_order_id = str(row.get("clientOrderId") or "").strip()
    if not order_id or not client_order_id:
        raise ProtectionVerificationError("effective_stop_loss_missing_exchange_identity")
    return {
        "order_id": order_id,
        "stop_client_order_id": client_order_id,
        "symbol": symbol.upper(),
        "position_side": position_side.upper(),
        "close_side": close_side.upper(),
        "quantity": str(expected_qty),
        "full_position_close": str(_decimal(row.get("origQty"), allow_zero=True) == 0).lower(),
        "stop_price": str(expected_stop),
        "trigger_by": trigger_by.upper(),
        "status": "ORDER_NEW",
        "verified": "true",
    }


async def verify_effective_stop_loss_from_exchange(
    client: Any,
    *,
    symbol: str,
    position_side: str,
    close_side: str,
    quantity: Any,
    stop_price: Any,
    trigger_by: str,
) -> dict[str, str]:
    """Read the live position and effective TP/SL, then verify exact coverage."""
    position_payload = await client.get_positions(symbol=symbol, side=position_side)
    position_rows = position_payload.get("data") if isinstance(position_payload, Mapping) else None
    if not isinstance(position_rows, list):
        raise ProtectionVerificationError("unexpected_position_response")
    matching_positions = [
        row for row in position_rows
        if isinstance(row, Mapping)
        and str(row.get("symbol", "")).upper() == symbol.upper()
        and str(row.get("side", "")).upper() == position_side.upper()
    ]
    if len(matching_positions) != 1:
        raise ProtectionVerificationError("open_position_missing_or_ambiguous")
    position = matching_positions[0]
    expected_qty = _decimal(quantity)
    actual_qty = _decimal(position.get("position"))
    available_qty = _decimal(position.get("available"), allow_zero=True)
    if actual_qty != expected_qty:
        raise ProtectionVerificationError("position_quantity_changed")
    if available_qty != expected_qty:
        raise ProtectionVerificationError("position_not_fully_available")

    payload = await client.list_open_algo_orders(symbol=symbol)
    verified = verify_effective_stop_loss(
        payload,
        symbol=symbol,
        position_side=position_side,
        close_side=close_side,
        quantity=quantity,
        stop_price=stop_price,
        trigger_by=trigger_by,
        available_quantity=available_qty,
    )
    verified["source"] = str(payload.get("source", "V2_OPEN_ALGO_ORDERS"))
    verified["position_quantity"] = str(actual_qty)
    verified["available_quantity"] = str(available_qty)
    return verified


def verify_effective_take_profit(
    payload: Mapping[str, Any],
    *,
    symbol: str,
    position_side: str,
    close_side: str,
    quantity: Any,
    take_profit_price: Any,
    trigger_by: str,
    available_quantity: Any | None = None,
) -> dict[str, str]:
    """Verify one unique active Toobit take-profit matching the requested protection."""
    if not isinstance(payload, Mapping) or payload.get("code") not in (None, 0, "0", "SUCCESS", 200, "200"):
        raise ProtectionVerificationError("unexpected_tpsl_response")
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise ProtectionVerificationError("unexpected_tpsl_data")
    expected_qty = _decimal(quantity)
    expected_price = _decimal(take_profit_price)
    available_matches = (
        available_quantity is None
        or _decimal(available_quantity, allow_zero=True) == expected_qty
    )
    matches = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise ProtectionVerificationError("invalid_tpsl_row")
        if str(row.get("stopOrderType", "")).upper() != "TAKE_PROFIT":
            continue
        if (
            str(row.get("status", "")).upper() == "ORDER_NEW"
            and str(row.get("symbol", "")).upper() == symbol.upper()
            and str(row.get("positionSide", "")).upper() == position_side.upper()
            and str(row.get("side", "")).upper() == close_side.upper()
            and _trigger_by(row) == trigger_by.upper()
            and available_matches
            and (
                _decimal(row.get("origQty"), allow_zero=True) == expected_qty
                or (
                    _decimal(row.get("origQty"), allow_zero=True) == 0
                    and available_quantity is not None
                    and _decimal(available_quantity) == expected_qty
                )
            )
            and _decimal(row.get("stopPrice")) == expected_price
        ):
            matches.append(row)
    if len(matches) != 1:
        reason = "effective_take_profit_missing" if not matches else "effective_take_profit_ambiguous"
        raise ProtectionVerificationError(reason)
    row = matches[0]
    order_id = str(row.get("orderId") or "").strip()
    client_order_id = str(row.get("clientOrderId") or "").strip()
    if not order_id or not client_order_id:
        raise ProtectionVerificationError("effective_take_profit_missing_exchange_identity")
    return {
        "order_id": order_id,
        "take_profit_client_order_id": client_order_id,
        "symbol": symbol.upper(),
        "position_side": position_side.upper(),
        "close_side": close_side.upper(),
        "quantity": str(expected_qty),
        "full_position_close": str(_decimal(row.get("origQty"), allow_zero=True) == 0).lower(),
        "take_profit_price": str(expected_price),
        "trigger_by": trigger_by.upper(),
        "status": "ORDER_NEW",
        "verified": "true",
    }


async def verify_effective_take_profit_from_exchange(
    client: Any,
    *,
    symbol: str,
    position_side: str,
    close_side: str,
    quantity: Any,
    take_profit_price: Any,
    trigger_by: str,
) -> dict[str, str]:
    """Read live position and effective TP orders, then verify exact coverage."""
    position_payload = await client.get_positions(symbol=symbol, side=position_side)
    position_rows = position_payload.get("data") if isinstance(position_payload, Mapping) else None
    if not isinstance(position_rows, list):
        raise ProtectionVerificationError("unexpected_position_response")
    matching_positions = [
        row for row in position_rows
        if isinstance(row, Mapping)
        and str(row.get("symbol", "")).upper() == symbol.upper()
        and str(row.get("side", "")).upper() == position_side.upper()
    ]
    if len(matching_positions) != 1:
        raise ProtectionVerificationError("open_position_missing_or_ambiguous")
    position = matching_positions[0]
    expected_qty = _decimal(quantity)
    actual_qty = _decimal(position.get("position"))
    available_qty = _decimal(position.get("available"), allow_zero=True)
    if actual_qty != expected_qty:
        raise ProtectionVerificationError("position_quantity_changed")
    if available_qty != expected_qty:
        raise ProtectionVerificationError("position_not_fully_available")

    payload = await client.list_open_algo_orders(symbol=symbol)
    verified = verify_effective_take_profit(
        payload,
        symbol=symbol,
        position_side=position_side,
        close_side=close_side,
        quantity=quantity,
        take_profit_price=take_profit_price,
        trigger_by=trigger_by,
        available_quantity=available_qty,
    )
    verified["source"] = str(payload.get("source", "V2_OPEN_ALGO_ORDERS"))
    verified["position_quantity"] = str(actual_qty)
    verified["available_quantity"] = str(available_qty)
    return verified
