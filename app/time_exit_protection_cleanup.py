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


async def resize_owned_protection_for_remainder(
    *, client: Any, candidate: Mapping[str, Any], remaining_quantity: Any,
) -> dict[str, Any]:
    """Resize both exact SAMER fixed TP/SL legs and prove the effective result.

    No price is inferred: both trigger prices and trigger sources are copied
    from the freshly-read, exact saved exchange orders. If Toobit does not
    return exactly one verified SL and TP at the remaining size, the caller
    must keep the position in recovery-required state.
    """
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
    protection = candidate.get("protection")
    if not symbol or side not in {"LONG", "SHORT"} or not isinstance(protection, Mapping):
        raise TimeExitProtectionCleanupError("position_or_protection_identity_missing")
    stop_id = str(protection.get("stop_loss_order_id") or "").strip()
    target_id = str(protection.get("take_profit_order_id") or "").strip()
    if not stop_id or not target_id or stop_id == target_id:
        raise TimeExitProtectionCleanupError("saved_protection_order_ids_invalid")
    remaining = _decimal(remaining_quantity, "remaining_position_quantity")
    if remaining <= 0:
        raise TimeExitProtectionCleanupError("remaining_position_must_be_positive")

    position_payload = await client.get_positions(symbol=symbol, side=side)
    rows = _data(position_payload)
    if not isinstance(rows, list):
        raise TimeExitProtectionCleanupError("position_snapshot_invalid")
    matches = [
        row for row in rows
        if isinstance(row, Mapping)
        and str(row.get("symbol") or "").upper() == symbol
        and str(row.get("side") or "").upper() == side
    ]
    if len(matches) != 1:
        raise TimeExitProtectionCleanupError("remaining_position_missing_or_ambiguous")
    if (
        _decimal(matches[0].get("position"), "position_quantity") != remaining
        or _decimal(matches[0].get("available"), "available_quantity") != remaining
    ):
        raise TimeExitProtectionCleanupError("remaining_position_quantity_changed")

    snapshot = await client.list_open_tpsl_orders(symbol=symbol)
    algo_rows = _data(snapshot)
    if not isinstance(algo_rows, list) or any(not isinstance(row, Mapping) for row in algo_rows):
        raise TimeExitProtectionCleanupError("tpsl_snapshot_invalid")
    active = [
        row for row in algo_rows
        if str(row.get("symbol") or "").upper() == symbol
        and str(row.get("positionSide") or "").upper() == side
        and str(row.get("status") or "").upper() == "ORDER_NEW"
    ]
    if len(active) != 2:
        raise TimeExitProtectionCleanupError("active_protection_set_not_exactly_two")
    by_id = {str(row.get("orderId") or "").strip(): row for row in active}
    if len(by_id) != 2 or "" in by_id:
        raise TimeExitProtectionCleanupError("active_protection_identity_invalid")
    by_leg = {str(row.get("stopOrderType") or "").upper(): row for row in active}
    if set(by_leg) != {"STOP_LOSS", "TAKE_PROFIT"}:
        raise TimeExitProtectionCleanupError("protection_legs_missing_or_duplicate")
    stop = by_leg["STOP_LOSS"]
    target = by_leg["TAKE_PROFIT"]
    for row in (stop, target):
        if str(row.get("stopType") or "").upper() != "FIXED_STOP":
            raise TimeExitProtectionCleanupError("protection_leg_not_fixed_or_mismatched")
    stop_price = _decimal(stop.get("stopPrice"), "stop_loss_price")
    target_price = _decimal(target.get("stopPrice"), "take_profit_price")
    if stop_price <= 0 or target_price <= 0:
        raise TimeExitProtectionCleanupError("protection_trigger_price_invalid")
    sl_trigger = str(stop.get("triggerBy") or "CONTRACT_PRICE").upper()
    tp_trigger = str(target.get("triggerBy") or "CONTRACT_PRICE").upper()
    if sl_trigger not in {"CONTRACT_PRICE", "MARK_PRICE"} or tp_trigger not in {"CONTRACT_PRICE", "MARK_PRICE"}:
        raise TimeExitProtectionCleanupError("protection_trigger_source_invalid")

    # Set-Trading-Stop may succeed at Toobit while its HTTP acknowledgement is
    # lost. On restart, replacement order IDs can differ from the saved IDs.
    # Accept only an exact, freshly-read pair at the remaining size and with
    # the original trigger prices/sources; this is a read-only recovery path.
    # Toobit uses origQty=0 for full-position-close protection; it is a valid
    # original state that must be resized explicitly to the partial remainder.
    stop_size = _decimal(stop.get("origQty"), "stop_loss_quantity", zero=True)
    target_size = _decimal(target.get("origQty"), "take_profit_quantity", zero=True)
    current_ids = set(by_id)
    saved_geometry = (
        protection.get("stop_loss_price"),
        protection.get("take_profit_price"),
        protection.get("sl_trigger_by"),
        protection.get("tp_trigger_by"),
    )
    if current_ids != {stop_id, target_id} and stop_size == remaining and target_size == remaining:
        if any(value in (None, "") for value in saved_geometry):
            raise TimeExitProtectionCleanupError("saved_protection_geometry_missing_for_replacement")
        if (
            stop_price != _decimal(saved_geometry[0], "saved_stop_loss_price")
            or target_price != _decimal(saved_geometry[1], "saved_take_profit_price")
            or sl_trigger != str(saved_geometry[2]).upper()
            or tp_trigger != str(saved_geometry[3]).upper()
        ):
            raise TimeExitProtectionCleanupError("replacement_protection_geometry_mismatch")
    if stop_size == remaining and target_size == remaining:
        if current_ids == {stop_id, target_id} or all(value not in (None, "") for value in saved_geometry):
            if all(value not in (None, "") for value in saved_geometry) and (
                stop_price != _decimal(saved_geometry[0], "saved_stop_loss_price")
                or target_price != _decimal(saved_geometry[1], "saved_take_profit_price")
                or sl_trigger != str(saved_geometry[2]).upper()
                or tp_trigger != str(saved_geometry[3]).upper()
            ):
                raise TimeExitProtectionCleanupError("protection_geometry_changed_during_recovery")
        final_position = await client.get_positions(symbol=symbol, side=side)
        final_rows = _data(final_position)
        if not isinstance(final_rows, list):
            raise TimeExitProtectionCleanupError("final_position_snapshot_invalid")
        final_matches = [
            row for row in final_rows
            if isinstance(row, Mapping)
            and str(row.get("symbol") or "").upper() == symbol
            and str(row.get("side") or "").upper() == side
        ]
        if len(final_matches) != 1 or (
            _decimal(final_matches[0].get("position"), "final_position_quantity") != remaining
            or _decimal(final_matches[0].get("available"), "final_available_quantity") != remaining
        ):
            raise TimeExitProtectionCleanupError("position_changed_during_protection_resize")
        return {
            "status": "REMAINDER_PROTECTION_VERIFIED",
            "remaining_quantity": format(remaining, "f"),
            "stop_loss_order_id": str(stop.get("orderId") or "").strip(),
            "take_profit_order_id": str(target.get("orderId") or "").strip(),
            "stop_loss_price": format(stop_price, "f"),
            "take_profit_price": format(target_price, "f"),
            "sl_trigger_by": sl_trigger,
            "tp_trigger_by": tp_trigger,
            "recovered_existing_resize": True,
        }
    if set(by_id) != {stop_id, target_id}:
        raise TimeExitProtectionCleanupError("saved_protection_identity_mismatch")

    await client.set_trading_stop(
        symbol=symbol,
        side=side,
        stop_loss=format(stop_price, "f"),
        take_profit=format(target_price, "f"),
        sl_trigger_by=sl_trigger,
        tp_trigger_by=tp_trigger,
        sl_size=format(remaining, "f"),
        tp_size=format(remaining, "f"),
    )

    verified_payload = await client.list_open_tpsl_orders(symbol=symbol)
    verified_rows = _data(verified_payload)
    if not isinstance(verified_rows, list) or any(not isinstance(row, Mapping) for row in verified_rows):
        raise TimeExitProtectionCleanupError("resized_tpsl_readback_invalid")
    verified = [
        row for row in verified_rows
        if str(row.get("symbol") or "").upper() == symbol
        and str(row.get("positionSide") or "").upper() == side
        and str(row.get("status") or "").upper() == "ORDER_NEW"
    ]
    if len(verified) != 2:
        raise TimeExitProtectionCleanupError("resized_tpsl_set_not_exactly_two")
    by_leg = {str(row.get("stopOrderType") or "").upper(): row for row in verified}
    if set(by_leg) != {"STOP_LOSS", "TAKE_PROFIT"}:
        raise TimeExitProtectionCleanupError("resized_tpsl_legs_missing_or_duplicate")
    for leg, expected_price, expected_trigger in (
        ("STOP_LOSS", stop_price, sl_trigger),
        ("TAKE_PROFIT", target_price, tp_trigger),
    ):
        row = by_leg[leg]
        if (
            str(row.get("stopType") or "").upper() != "FIXED_STOP"
            or str(row.get("triggerBy") or "CONTRACT_PRICE").upper() != expected_trigger
            or _decimal(row.get("stopPrice"), f"{leg.lower()}_readback_price") != expected_price
            or _decimal(row.get("origQty"), f"{leg.lower()}_readback_quantity") != remaining
            or not str(row.get("orderId") or "").strip()
        ):
            raise TimeExitProtectionCleanupError(f"resized_{leg.lower()}_readback_mismatch")
    final_position = await client.get_positions(symbol=symbol, side=side)
    final_rows = _data(final_position)
    if not isinstance(final_rows, list):
        raise TimeExitProtectionCleanupError("final_position_snapshot_invalid")
    final_matches = [
        row for row in final_rows
        if isinstance(row, Mapping)
        and str(row.get("symbol") or "").upper() == symbol
        and str(row.get("side") or "").upper() == side
    ]
    if len(final_matches) != 1 or (
        _decimal(final_matches[0].get("position"), "final_position_quantity") != remaining
        or _decimal(final_matches[0].get("available"), "final_available_quantity") != remaining
    ):
        raise TimeExitProtectionCleanupError("position_changed_during_protection_resize")
    return {
        "status": "REMAINDER_PROTECTION_VERIFIED",
        "remaining_quantity": format(remaining, "f"),
        "stop_loss_order_id": str(by_leg["STOP_LOSS"]["orderId"]),
        "take_profit_order_id": str(by_leg["TAKE_PROFIT"]["orderId"]),
        "stop_loss_price": format(stop_price, "f"),
        "take_profit_price": format(target_price, "f"),
        "sl_trigger_by": sl_trigger,
        "tp_trigger_by": tp_trigger,
    }
