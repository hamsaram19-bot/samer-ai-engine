"""Fail-closed single-position executor for SAMER-owned six-hour exits.

The caller supplies a lifecycle candidate produced by the authenticated
ownership reconciler. This module never discovers ownership from symbol/side
alone, never retries a close submission, and never removes protection while a
non-flat position remains.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from app.time_exit_policy import evaluate_time_exit_eligibility
from app.time_exit_protection_cleanup import (
    cancel_owned_protection_after_flat,
    resize_owned_protection_for_remainder,
)
from app.time_exit_ledger import SQLiteTimeExitLedger


class TimeExitExecutionError(RuntimeError):
    """A time-exit could not be completed or proven safe."""


def _decimal(value: Any, field: str, *, zero: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise TimeExitExecutionError(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise TimeExitExecutionError(f"invalid_{field}") from None
    if not result.is_finite() or result < 0 or (not zero and result == 0):
        raise TimeExitExecutionError(f"invalid_{field}")
    return result


def _data(payload: Any) -> Any:
    return payload.get("data") if isinstance(payload, Mapping) else None


def _position_snapshot(payload: Any, candidate: Mapping[str, Any]) -> tuple[Decimal, Decimal]:
    rows = _data(payload)
    if not isinstance(rows, list) or any(not isinstance(row, Mapping) for row in rows):
        raise TimeExitExecutionError("fresh_position_snapshot_invalid")
    symbol = str(candidate["symbol"]).upper()
    side = str(candidate["position_side"]).upper()
    matches = [
        row for row in rows
        if str(row.get("symbol") or "").upper() == symbol
        and str(row.get("side") or "").upper() == side
    ]
    # Toobit may return an empty array for a symbol/side with no open
    # position. Because this request is already scoped to the exact symbol
    # and side, an empty valid array is a flat readback; unrelated rows are
    # still rejected below.
    if not rows:
        return Decimal("0"), Decimal("0")
    if len(matches) != 1:
        raise TimeExitExecutionError("fresh_position_missing_or_ambiguous")
    return (
        _decimal(matches[0].get("position"), "position_quantity", zero=True),
        _decimal(matches[0].get("available"), "available_quantity", zero=True),
    )


def _order_data(payload: Any) -> Mapping[str, Any]:
    data = _data(payload)
    if isinstance(data, list):
        if len(data) != 1 or not isinstance(data[0], Mapping):
            raise TimeExitExecutionError("close_order_response_ambiguous")
        return data[0]
    if not isinstance(data, Mapping):
        raise TimeExitExecutionError("close_order_response_invalid")
    return data


def _order_status(row: Mapping[str, Any]) -> str:
    status = str(row.get("status") or row.get("orderStatus") or "").upper()
    aliases = {
        "ORDER_FILLED": "FILLED", "ORDER_PARTIALLY_FILLED": "PARTIALLY_FILLED",
        "ORDER_NEW": "NEW", "ORDER_CANCELED": "CANCELED",
        "ORDER_CANCELLED": "CANCELLED", "ORDER_REJECTED": "REJECTED",
    }
    return aliases.get(status, status)


def _executed(row: Mapping[str, Any]) -> Decimal:
    for key in ("executedQty", "executedQuantity", "dealQuantity", "cumQty"):
        if row.get(key) not in (None, ""):
            return _decimal(row[key], "executed_quantity", zero=True)
    raise TimeExitExecutionError("close_order_execution_quantity_missing")


class ToobitTimeExitExecutor:
    """Serialize and execute one fully-owned time exit; no blind retries."""

    def __init__(self, *, client: Any, ledger: SQLiteTimeExitLedger) -> None:
        self.client = client
        self.ledger = ledger
        self._lock = asyncio.Lock()

    async def execute(self, candidate: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
        async with self._lock:
            if not isinstance(candidate, Mapping):
                raise TimeExitExecutionError("candidate_invalid")
            decision = evaluate_time_exit_eligibility(dict(candidate), now_ms=now_ms)
            if not decision.get("eligible"):
                return {"state": "BLOCKED", "reason": decision.get("reason")}
            symbol = decision["symbol"]
            side = decision["position_side"]
            key = decision["position_key"]
            quantity, available = _position_snapshot(
                await self.client.get_positions(symbol=symbol, side=side), candidate
            )
            expected = _decimal(candidate.get("exchange_contracts"), "candidate_quantity")
            expected_available = _decimal(candidate.get("available_contracts"), "candidate_available_quantity")
            if quantity != expected or available != expected_available or quantity != available:
                raise TimeExitExecutionError("fresh_position_quantity_mismatch_or_not_fully_available")
            if quantity <= 0:
                raise TimeExitExecutionError("position_already_flat_or_zero")

            protection = candidate.get("protection")
            if not isinstance(protection, Mapping):
                raise TimeExitExecutionError("verified_protection_metadata_missing")
            stop_id = str(protection.get("stop_loss_order_id") or "").strip()
            target_id = str(protection.get("take_profit_order_id") or "").strip()
            if not stop_id or not target_id or stop_id == target_id:
                raise TimeExitExecutionError("verified_protection_ids_missing_or_ambiguous")
            algo = await self.client.list_open_algo_orders(symbol=symbol)
            algo_rows = _data(algo)
            if not isinstance(algo_rows, list) or any(not isinstance(row, Mapping) for row in algo_rows):
                raise TimeExitExecutionError("fresh_protection_snapshot_invalid")
            active = [
                row for row in algo_rows
                if str(row.get("symbol") or "").upper() == symbol
                and str(row.get("positionSide") or "").upper() == side
                and str(row.get("status") or "").upper() == "ORDER_NEW"
            ]
            active_ids = {str(row.get("orderId") or "").strip() for row in active}
            if active_ids != {stop_id, target_id}:
                raise TimeExitExecutionError("protection_set_not_exactly_verified")
            active_by_id = {str(row.get("orderId") or "").strip(): row for row in active}
            stop_row = active_by_id[stop_id]
            target_row = active_by_id[target_id]
            if (
                str(stop_row.get("stopOrderType") or "").upper() != "STOP_LOSS"
                or str(target_row.get("stopOrderType") or "").upper() != "TAKE_PROFIT"
                or str(stop_row.get("stopType") or "").upper() != "FIXED_STOP"
                or str(target_row.get("stopType") or "").upper() != "FIXED_STOP"
            ):
                raise TimeExitExecutionError("protection_legs_not_exact_fixed_tpsl")
            stop_price = _decimal(stop_row.get("stopPrice"), "stop_loss_price")
            target_price = _decimal(target_row.get("stopPrice"), "take_profit_price")
            stop_trigger = str(stop_row.get("triggerBy") or "CONTRACT_PRICE").upper()
            target_trigger = str(target_row.get("triggerBy") or "CONTRACT_PRICE").upper()
            if (
                stop_trigger not in {"CONTRACT_PRICE", "MARK_PRICE"}
                or target_trigger not in {"CONTRACT_PRICE", "MARK_PRICE"}
            ):
                raise TimeExitExecutionError("protection_trigger_source_invalid")

            # A position key is single-use. Inspect the durable ledger before
            # minting a new client ID; a prior/ambiguous intent must never be
            # turned into a conflicting second submission attempt.
            existing_intent = self.ledger.get(key)
            if existing_intent is not None:
                return {
                    "state": existing_intent.get("state"),
                    "reason": "existing_intent_no_resubmit",
                }

            client_id = "SAMER6H" + uuid.uuid4().hex[:24]
            intent = self.ledger.register_submission(
                position_key=key, symbol=symbol, position_side=side,
                entry_exchange_order_id=decision["entry_exchange_order_id"],
                policy_version=decision["policy_version"],
                client_order_id=client_id, requested_quantity=quantity,
                recovery_metadata={
                    "status": "MAPPED",
                    "trade_history_verified": True,
                    "lifecycle_verified": True,
                    "available_quantity_matches": True,
                    "first_open_time_ms": int(candidate["first_open_time_ms"]),
                    "exchange_contracts": str(quantity),
                    "available_contracts": str(available),
                    "protection": {
                        "stop_loss_order_id": stop_id,
                        "take_profit_order_id": target_id,
                        "stop_loss_client_order_id": str(protection.get("stop_loss_client_order_id") or ""),
                        "take_profit_client_order_id": str(protection.get("take_profit_client_order_id") or ""),
                        "stop_loss_price": format(stop_price, "f"),
                        "take_profit_price": format(target_price, "f"),
                        "sl_trigger_by": stop_trigger,
                        "tp_trigger_by": target_trigger,
                    },
                },
            )
            if intent.get("submission_claimed") is not True:
                return {"state": intent.get("state"), "reason": "existing_intent_no_resubmit"}

            try:
                submitted = await self.client.create_close_order_v1(
                    symbol=symbol, position_side=side, quantity=quantity,
                    new_client_order_id=client_id,
                )
            except Exception as exc:
                self.ledger.mark_ambiguous(
                    position_key=key, detail=f"close_submission_outcome_unknown:{type(exc).__name__}"
                )
                return {"state": "AMBIGUOUS", "client_order_id": client_id}

            try:
                row = _order_data(submitted)
                status = _order_status(row)
                order_id = str(row.get("orderId") or row.get("orderID") or "").strip()
                if order_id:
                    self.ledger.mark_acknowledged(position_key=key, exchange_order_id=order_id)
                self.ledger.reconcile(
                    position_key=key, exchange_status=status,
                    executed_quantity=_executed(row), exchange_order_id=order_id or None,
                )
            except Exception:
                self.ledger.mark_ambiguous(position_key=key, detail="close_acknowledgement_unverifiable")
                return {"state": "AMBIGUOUS", "client_order_id": client_id}

            if status in {"NEW", "PARTIALLY_FILLED"}:
                try:
                    await self.client.cancel_close_order_v1(
                        symbol=symbol, orig_client_order_id=client_id
                    )
                    row = _order_data(await self.client.get_close_order_v1(
                        symbol=symbol, orig_client_order_id=client_id
                    ))
                    status = _order_status(row)
                    self.ledger.reconcile(
                        position_key=key, exchange_status=status,
                        executed_quantity=_executed(row),
                        exchange_order_id=str(row.get("orderId") or row.get("orderID") or "") or None,
                    )
                except Exception:
                    self.ledger.mark_ambiguous(
                        position_key=key, detail="partial_close_cancel_or_readback_unknown"
                    )
                    return {"state": "AMBIGUOUS", "client_order_id": client_id}

            final_qty, final_available = _position_snapshot(
                await self.client.get_positions(symbol=symbol, side=side), candidate
            )
            if final_qty > 0 or final_available > 0:
                if final_qty <= 0 or final_available != final_qty:
                    return {
                        "state": "PARTIAL_RECOVERY_REQUIRED",
                        "client_order_id": client_id,
                        "remaining_quantity": str(final_qty),
                        "protection_orders_left_untouched": True,
                        "protection_coverage_verified": False,
                        "reason": "remaining_position_not_fully_available",
                    }
                try:
                    resized = await resize_owned_protection_for_remainder(
                        client=self.client,
                        candidate=candidate,
                        remaining_quantity=final_qty,
                    )
                    metadata = json.loads(
                        (self.ledger.get(key) or {}).get("recovery_metadata_json") or "{}"
                    )
                    metadata["protection"] = {
                        **dict(metadata.get("protection") or {}),
                        "stop_loss_order_id": resized["stop_loss_order_id"],
                        "take_profit_order_id": resized["take_profit_order_id"],
                    }
                    metadata["remaining_quantity"] = resized["remaining_quantity"]
                    metadata["remainder_protection_verified"] = True
                    metadata["remainder_protection_verified_at_ms"] = int(now_ms)
                    self.ledger.update_recovery_metadata(
                        position_key=key, recovery_metadata=metadata,
                    )
                    return {
                        "state": "PARTIAL_PROTECTION_VERIFIED",
                        "client_order_id": client_id,
                        "remaining_quantity": resized["remaining_quantity"],
                        "protection_orders_left_untouched": False,
                        "protection_coverage_verified": True,
                        "protection": resized,
                    }
                except Exception as exc:
                    return {
                        "state": "PARTIAL_RECOVERY_REQUIRED",
                        "client_order_id": client_id,
                        "remaining_quantity": str(final_qty),
                        "protection_coverage_verified": False,
                        "reason": f"remainder_protection_resize_unverified:{type(exc).__name__}",
                    }
            if status != "FILLED":
                self.ledger.mark_ambiguous(
                    position_key=key, detail="flat_position_without_verified_full_close_order"
                )
                return {"state": "AMBIGUOUS", "client_order_id": client_id}

            await cancel_owned_protection_after_flat(client=self.client, candidate=candidate)
            self.ledger.verify_flat(
                position_key=key, exchange_order_status=status,
                executed_quantity=_executed(row), position_quantity=final_qty,
                available_quantity=final_available, active_protection_order_count=0,
            )
            return {"state": "VERIFIED", "client_order_id": client_id, "closed_quantity": str(quantity)}
