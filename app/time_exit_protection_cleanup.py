"""Post-fill cleanup for SAMER-owned Toobit time exits.

This module never submits a position close. It only cancels the exact TP/SL
orders already bound to a verified SAMER lifecycle after the exchange position
has independently read back flat, then verifies no same-side TP/SL remains.
"""
from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any


class TimeExitProtectionCleanupError(RuntimeError):
    """The post-close protection cleanup could not be proven safe."""


def _data(payload: Any) -> Any:
    return payload.get("data") if isinstance(payload, Mapping) else None


def _decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise TimeExitProtectionCleanupError(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise TimeExitProtectionCleanupError(f"invalid_{field}") from None
    if not result.is_finite() or result < 0:
        raise TimeExitProtectionCleanupError(f"invalid_{field}")
    return result


def _flat_position(payload: Any, *, symbol: str, side: str) -> None:
    rows = _data(payload)
    if not isinstance(rows, list):
        raise TimeExitProtectionCleanupError("position_snapshot_invalid")
    # The endpoint is queried for one exact symbol/side; a valid empty
    # response means there is no remaining position to protect.
    if not rows:
        return
    matches = [
        row for row in rows
        if isinstance(row, Mapping)
        and str(row.get("symbol") or "").upper() == symbol
        and str(row.get("side") or "").upper() == side
    ]
    if len(matches) != 1:
        raise TimeExitProtectionCleanupError("position_snapshot_missing_or_ambiguous")
    row = matches[0]
    if _decimal(row.get("position"), "position_quantity") != 0:
        raise TimeExitProtectionCleanupError("position_not_flat_before_tpsl_cleanup")
    if _decimal(row.get("available"), "available_quantity") != 0:
        raise TimeExitProtectionCleanupError("available_quantity_not_flat_before_tpsl_cleanup")


async def cancel_owned_protection_after_flat(
    *, client: Any, candidate: Mapping[str, Any],
) -> dict[str, Any]:
    """Cancel only audited SAMER TP/SL IDs, and only after exchange flat readback."""
    if not isinstance(candidate, Mapping):
        raise TimeExitProtectionCleanupError("candidate_invalid")
    if (
        candidate.get("status") != "MAPPED"
        or candidate.get("trade_history_verified") is not True
        or candidate.get("lifecycle_verified") is not True
    ):
        raise TimeExitProtectionCleanupError("position_ownership_unverified")
    symbol = str(candidate.get("symbol") or "").strip().upper()
    side = str(candidate.get("position_side") or "").strip().upper()
    position_key = str(candidate.get("position_key") or "").strip()
    protection = candidate.get("protection")
    if (
        not symbol or not side in {"LONG", "SHORT"} or not position_key
        or not isinstance(protection, Mapping)
    ):
        raise TimeExitProtectionCleanupError("position_or_protection_identity_missing")
    stop_id = str(protection.get("stop_loss_order_id") or "").strip()
    target_id = str(protection.get("take_profit_order_id") or "").strip()
    if not stop_id or not target_id or stop_id == target_id:
        raise TimeExitProtectionCleanupError("saved_protection_order_ids_invalid")

    awaitable_position = await client.get_positions(symbol=symbol, side=side)
    _flat_position(awaitable_position, symbol=symbol, side=side)
    snapshot = await client.list_open_algo_orders(symbol=symbol)
    rows = _data(snapshot)
    if not isinstance(rows, list) or any(not isinstance(row, Mapping) for row in rows):
        raise TimeExitProtectionCleanupError("tpsl_snapshot_invalid")
    relevant = [
        row for row in rows
        if str(row.get("symbol") or "").upper() == symbol
        and str(row.get("positionSide") or "").upper() == side
        and str(row.get("status") or "").upper() == "ORDER_NEW"
    ]
    known = {stop_id, target_id}
    if any(str(row.get("orderId") or "").strip() not in known for row in relevant):
        raise TimeExitProtectionCleanupError("unrecognized_active_algo_order_after_close")

    canceled: list[str] = []
    active_ids = {str(row.get("orderId") or "").strip() for row in relevant}
    for order_id in (stop_id, target_id):
        if order_id in active_ids:
            await client.cancel_algo_order_v2(order_id=order_id)
            canceled.append(order_id)

    final_position = await client.get_positions(symbol=symbol, side=side)
    _flat_position(final_position, symbol=symbol, side=side)
    final_snapshot = await client.list_open_algo_orders(symbol=symbol)
    final_rows = _data(final_snapshot)
    if not isinstance(final_rows, list) or any(not isinstance(row, Mapping) for row in final_rows):
        raise TimeExitProtectionCleanupError("final_tpsl_snapshot_invalid")
    remaining = [
        row for row in final_rows
        if str(row.get("symbol") or "").upper() == symbol
        and str(row.get("positionSide") or "").upper() == side
        and str(row.get("status") or "").upper() == "ORDER_NEW"
    ]
    if remaining:
        raise TimeExitProtectionCleanupError("active_tpsl_remains_after_cleanup")
    return {
        "status": "PROTECTION_CLEANUP_VERIFIED",
        "position_key": position_key,
        "symbol": symbol,
        "position_side": side,
        "canceled_order_ids": canceled,
        "active_protection_orders_remaining": 0,
    }
