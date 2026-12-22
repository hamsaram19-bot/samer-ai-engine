"""Verified, single-leg adaptive stop amendment orchestration.

This module never opens/closes positions and never changes take-profit orders.
Callers must provide fresh, exchange-read snapshots and durable intent callbacks.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Mapping

from app.toobit_tpsl_lifecycle import (
    ProtectionVerificationError,
    verify_effective_stop_loss,
    verify_effective_take_profit,
)


class AdaptiveProtectionError(RuntimeError):
    """A stop amendment could not be proven safe and effective."""


IntentBegin = Callable[[str, str], bool]
IntentFinish = Callable[[str, str, str | None], None]


def _positive(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise AdaptiveProtectionError(f"invalid_{field}") from None
    if not result.is_finite() or result <= 0:
        raise AdaptiveProtectionError(f"invalid_{field}")
    return result


def _validate_tightening(side: str, old: Decimal, new: Decimal, mark: Decimal) -> None:
    if side == "LONG":
        if not old < new < mark:
            raise AdaptiveProtectionError("long_stop_must_tighten_below_mark")
    elif side == "SHORT":
        if not mark < new < old:
            raise AdaptiveProtectionError("short_stop_must_tighten_above_mark")
    else:
        raise AdaptiveProtectionError("invalid_position_side")


async def amend_and_verify_adaptive_stop(
    *,
    client: Any,
    symbol: str,
    position_side: str,
    quantity: Any,
    available_quantity: Any,
    mark_price: Any,
    current_stop_price: Any,
    proposed_stop_price: Any,
    take_profit_price: Any,
    trigger_by: str,
    take_profit_trigger_by: str,
    stop_order: Mapping[str, Any],
    intent_key: str,
    begin_intent: IntentBegin,
    finish_intent: IntentFinish,
) -> dict[str, Any]:
    """Amend exactly one existing fixed SL and verify both protection legs.

    Existing TP is read and preserved. Any ambiguous write/readback remains
    AMBIGUOUS in durable storage and is never retried here.
    """
    symbol = str(symbol).strip().upper()
    side = str(position_side).strip().upper()
    close_side = "SELL" if side == "LONG" else "BUY" if side == "SHORT" else ""
    if not symbol or not close_side:
        raise AdaptiveProtectionError("invalid_position_identity")
    qty = _positive(quantity, "quantity")
    available = _positive(available_quantity, "available_quantity")
    if qty != available:
        raise AdaptiveProtectionError("position_not_fully_available")
    mark = _positive(mark_price, "mark_price")
    old_stop = _positive(current_stop_price, "current_stop_price")
    new_stop = _positive(proposed_stop_price, "proposed_stop_price")
    target = _positive(take_profit_price, "take_profit_price")
    if trigger_by not in {"MARK_PRICE", "CONTRACT_PRICE"} or take_profit_trigger_by not in {"MARK_PRICE", "CONTRACT_PRICE"}:
        raise AdaptiveProtectionError("invalid_trigger_by")
    _validate_tightening(side, old_stop, new_stop, mark)
    if (side == "LONG" and target <= mark) or (side == "SHORT" and target >= mark):
        raise AdaptiveProtectionError("take_profit_not_bracketing_mark")
    if not isinstance(stop_order, Mapping):
        raise AdaptiveProtectionError("stop_order_snapshot_missing")
    order_id = str(stop_order.get("orderId") or "").strip()
    if (
        not order_id
        or str(stop_order.get("symbol", "")).upper() != symbol
        or str(stop_order.get("positionSide", "")).upper() != side
        or str(stop_order.get("side", "")).upper() != close_side
        or str(stop_order.get("stopOrderType", "")).upper() != "STOP_LOSS"
        or str(stop_order.get("status", "")).upper() != "ORDER_NEW"
        or str(stop_order.get("stopType", "FIXED_STOP")).upper() != "FIXED_STOP"
        or _positive(stop_order.get("stopPrice"), "exchange_stop_price") != old_stop
        or str(stop_order.get("triggerBy") or "CONTRACT_PRICE").upper() != trigger_by
    ):
        raise AdaptiveProtectionError("stop_order_identity_or_state_mismatch")
    # Refresh the exact live position immediately before recording the intent.
    # A stop calculated from an older mark must not be submitted if the market
    # has crossed it or the position quantity has changed.
    try:
        preflight = await client.get_positions(symbol=symbol, side=side)
        preflight_rows = preflight.get("data") if isinstance(preflight, Mapping) else None
        if not isinstance(preflight_rows, list):
            raise AdaptiveProtectionError("preflight_position_read_invalid")
        preflight_matches = [
            row for row in preflight_rows
            if isinstance(row, Mapping)
            and str(row.get("symbol", "")).upper() == symbol
            and str(row.get("side", "")).upper() == side
        ]
        if len(preflight_matches) != 1:
            raise AdaptiveProtectionError("preflight_position_ambiguous")
        live_position = preflight_matches[0]
        if _positive(live_position.get("position"), "preflight_position") != qty:
            raise AdaptiveProtectionError("position_quantity_changed_before_amendment")
        if _positive(live_position.get("available"), "preflight_available") != qty:
            raise AdaptiveProtectionError("position_not_fully_available_before_amendment")
        fresh_mark = _positive(live_position.get("markPrice"), "preflight_mark_price")
        _validate_tightening(side, old_stop, new_stop, fresh_mark)
        if (side == "LONG" and target <= fresh_mark) or (side == "SHORT" and target >= fresh_mark):
            raise AdaptiveProtectionError("take_profit_no_longer_brackets_live_mark")
    except AdaptiveProtectionError:
        raise
    except Exception as exc:
        raise AdaptiveProtectionError("preflight_position_read_failed") from exc

    if not begin_intent(intent_key, f"{order_id}|{old_stop}|{new_stop}"):
        raise AdaptiveProtectionError("adaptive_stop_intent_already_unresolved")

    try:
        # amend_fixed_tpsl_order performs an exact-ID exchange preflight and
        # returns a replacement identity; no broad symbol-based amendment.
        amended = await client.amend_fixed_tpsl_order(
            order_id=order_id,
            symbol=symbol,
            client_order_id=str(stop_order.get("clientOrderId") or "").strip() or None,
            full_position_close=Decimal(str(stop_order.get("origQty"))) == 0,
            expected_current_stop_price=format(old_stop, "f"),
            side=close_side,
            position_side=side,
            stop_order_type="STOP_LOSS",
            quantity=format(qty, "f"),
            stop_price=format(new_stop, "f"),
            trigger_by=trigger_by,
        )
        data = amended.get("data") if isinstance(amended, Mapping) else None
        new_order_id = str(data.get("orderId") or "").strip() if isinstance(data, Mapping) else ""
        new_client_id = str(data.get("clientOrderId") or "").strip() if isinstance(data, Mapping) else ""
        if not new_order_id or not new_client_id or new_order_id == order_id:
            raise AdaptiveProtectionError("replacement_identity_not_verified")

        positions_payload = await client.get_positions(symbol=symbol, side=side)
        position_rows = positions_payload.get("data") if isinstance(positions_payload, Mapping) else None
        if not isinstance(position_rows, list):
            raise AdaptiveProtectionError("position_readback_invalid")
        matches = [
            row for row in position_rows
            if isinstance(row, Mapping)
            and str(row.get("symbol", "")).upper() == symbol
            and str(row.get("side", "")).upper() == side
        ]
        if len(matches) != 1:
            raise AdaptiveProtectionError("position_readback_ambiguous")
        if _positive(matches[0].get("position"), "readback_position") != qty:
            raise AdaptiveProtectionError("position_quantity_changed_after_amendment")
        if _positive(matches[0].get("available"), "readback_available") != qty:
            raise AdaptiveProtectionError("position_not_fully_available_after_amendment")

        orders_payload = await client.list_open_algo_orders(symbol=symbol)
        verified_stop = verify_effective_stop_loss(
            orders_payload, symbol=symbol, position_side=side, close_side=close_side,
            quantity=qty, stop_price=new_stop, trigger_by=trigger_by,
            available_quantity=qty,
        )
        verified_tp = verify_effective_take_profit(
            orders_payload, symbol=symbol, position_side=side, close_side=close_side,
            quantity=qty, take_profit_price=target, trigger_by=take_profit_trigger_by,
            available_quantity=qty,
        )
        if verified_stop["order_id"] != new_order_id:
            raise AdaptiveProtectionError("replacement_stop_id_readback_mismatch")
        if verified_stop["stop_client_order_id"] != new_client_id:
            raise AdaptiveProtectionError("replacement_stop_client_id_readback_mismatch")
        finish_intent(intent_key, "VERIFIED", f"stop_id={new_order_id};tp_id={verified_tp['order_id']};exchange_readback_verified")
        return {
            "status": "VERIFIED",
            "symbol": symbol,
            "side": side,
            "quantity": format(qty, "f"),
            "old_stop_price": format(old_stop, "f"),
            "stop_price": format(new_stop, "f"),
            "take_profit_price": format(target, "f"),
            "old_stop_order_id": order_id,
            "stop_order_id": new_order_id,
            "take_profit_order_id": verified_tp["order_id"],
            "exchange_readback_verified": True,
        }
    except Exception as exc:
        # Never retry a write with an unknown outcome. Reconciliation must
        # inspect the exchange before this intent can be cleared.
        try:
            finish_intent(intent_key, "AMBIGUOUS", type(exc).__name__)
        except Exception:
            pass
        if isinstance(exc, AdaptiveProtectionError):
            raise
        if isinstance(exc, (ProtectionVerificationError, ValueError)):
            raise AdaptiveProtectionError(str(exc)) from exc
        safe_reason = (
            str(exc)[:160]
            if type(exc).__name__ == "ToobitV2OrderError"
            else type(exc).__name__
        )
        raise AdaptiveProtectionError(
            f"exchange_amendment_or_readback_failed:{safe_reason}"
        ) from exc
