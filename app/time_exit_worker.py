"""Periodic orchestration for the SAMER-owned six-hour exit policy.

The cycle accepts only a completed, read-only lifecycle audit. Scheduling is
kept separate from exchange mutations so deployment can remain feature-gated.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from typing import Any, Awaitable, Callable, Mapping

from app.time_exit_protection_cleanup import (
    cancel_owned_protection_after_flat,
    resize_owned_protection_for_remainder,
)

logger = logging.getLogger("samer.toobit.time_exit")


class TimeExitWorkerError(RuntimeError):
    pass


async def run_owned_time_exit_cycle(
    *,
    audit_provider: Callable[[], Awaitable[Mapping[str, Any]]],
    executor: Any,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Run one audited cycle; never infer ownership from account positions."""
    audit = await audit_provider()
    if not isinstance(audit, Mapping) or audit.get("status") != "completed":
        raise TimeExitWorkerError("lifecycle_audit_not_completed")
    results = audit.get("results")
    if not isinstance(results, list) or any(not isinstance(item, Mapping) for item in results):
        raise TimeExitWorkerError("lifecycle_audit_results_invalid")
    checked_at_ms = now_ms
    if checked_at_ms is None:
        checked_at_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    outcomes: list[dict[str, Any]] = []
    for item in results:
        if item.get("status") != "MAPPED":
            continue
        if (
            item.get("trade_history_verified") is not True
            or item.get("lifecycle_verified") is not True
            or item.get("available_quantity_matches") is not True
        ):
            outcomes.append({
                "position_key": item.get("position_key"),
                "state": "BLOCKED",
                "reason": "lifecycle_or_available_quantity_not_verified",
            })
            continue
        outcome = await executor.execute(dict(item), now_ms=checked_at_ms)
        outcomes.append({
            "position_key": item.get("position_key"),
            **(dict(outcome) if isinstance(outcome, Mapping) else {"state": "ERROR"}),
        })
    return {
        "status": "completed",
        "mode": "SAMER_OWNED_SIX_HOUR_TIME_EXIT_CYCLE",
        "audit_positions_seen": len(results),
        "mapped_candidates": sum(item.get("status") == "MAPPED" for item in results),
        "outcomes": outcomes,
        "live_order_submission": any(
            item.get("state") in {"VERIFIED", "PARTIAL_RECOVERY_REQUIRED", "AMBIGUOUS"}
            for item in outcomes
        ),
        "checked_at_ms": checked_at_ms,
    }


async def owned_time_exit_background_worker(
    *,
    cycle: Callable[[], Awaitable[Mapping[str, Any]]],
    enabled: Callable[[], bool],
    interval_seconds: int = 60,
) -> None:
    """Run a fail-closed worker; disabled by default at the caller's flag."""
    if isinstance(interval_seconds, bool) or not 10 <= interval_seconds <= 3600:
        raise ValueError("invalid_time_exit_worker_interval")
    while True:
        try:
            if enabled():
                result = await cycle()
                logger.info(
                    "OWNED_TIME_EXIT_CYCLE status=%s mapped=%s outcomes=%s",
                    result.get("status"), result.get("mapped_candidates"),
                    len(result.get("outcomes", [])),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("OWNED_TIME_EXIT_CYCLE_FAILED error=%s", type(exc).__name__)
        await asyncio.sleep(interval_seconds)


async def recover_pending_time_exit_intents(
    *,
    client: Any,
    ledger: Any,
    limit: int = 100,
) -> dict[str, Any]:
    """Reconcile persisted close intents after restart without resubmitting closes.

    Only a confirmed FILLED order plus a fresh flat position readback permits
    exact saved TP/SL cleanup. Partial or ambiguous outcomes leave protection
    untouched and remain visible for a later recovery cycle.
    """
    pending = ledger.list_pending(limit=limit)
    outcomes: list[dict[str, Any]] = []
    for intent in pending:
        key = str(intent.get("position_key") or "")
        client_id = str(intent.get("client_order_id") or "")
        symbol = str(intent.get("symbol") or "").upper()
        side = str(intent.get("position_side") or "").upper()
        try:
            metadata = json.loads(intent.get("recovery_metadata_json") or "{}")
            if (
                not key or not client_id or not symbol or side not in {"LONG", "SHORT"}
                or not isinstance(metadata, dict)
                or metadata.get("status") != "MAPPED"
                or metadata.get("trade_history_verified") is not True
                or metadata.get("lifecycle_verified") is not True
            ):
                outcomes.append({"position_key": key, "state": "BLOCKED", "reason": "persisted_ownership_metadata_invalid"})
                continue
            protection = metadata.get("protection")
            if not isinstance(protection, dict):
                outcomes.append({"position_key": key, "state": "BLOCKED", "reason": "persisted_protection_identity_missing"})
                continue
            candidate = {
                "status": "MAPPED",
                "trade_history_verified": True,
                "lifecycle_verified": True,
                "position_key": key,
                "symbol": symbol,
                "position_side": side,
                "protection": protection,
            }
            current_state = str(intent.get("state") or "").upper()
            order_row = None
            if current_state != "FILLED_PENDING_FLAT_READBACK":
                payload = await client.get_close_order_v1(
                    symbol=symbol, orig_client_order_id=client_id,
                )
                data = payload.get("data") if isinstance(payload, Mapping) else None
                if isinstance(data, list):
                    if len(data) != 1 or not isinstance(data[0], Mapping):
                        raise TimeExitWorkerError("close_order_readback_ambiguous")
                    order_row = data[0]
                elif isinstance(data, Mapping):
                    order_row = data
                else:
                    raise TimeExitWorkerError("close_order_readback_invalid")
                raw_status = str(order_row.get("status") or order_row.get("orderStatus") or "").upper()
                status = {
                    "ORDER_FILLED": "FILLED",
                    "ORDER_PARTIALLY_FILLED": "PARTIALLY_FILLED",
                    "ORDER_NEW": "NEW",
                    "ORDER_CANCELED": "CANCELED",
                    "ORDER_CANCELLED": "CANCELLED",
                    "ORDER_REJECTED": "REJECTED",
                }.get(raw_status, raw_status)
                if status in {"NEW", "PARTIALLY_FILLED"}:
                    await client.cancel_close_order_v1(
                        symbol=symbol, orig_client_order_id=client_id,
                    )
                    payload = await client.get_close_order_v1(
                        symbol=symbol, orig_client_order_id=client_id,
                    )
                    data = payload.get("data") if isinstance(payload, Mapping) else None
                    if isinstance(data, list):
                        if len(data) != 1 or not isinstance(data[0], Mapping):
                            raise TimeExitWorkerError("close_order_cancel_readback_ambiguous")
                        order_row = data[0]
                    elif isinstance(data, Mapping):
                        order_row = data
                    else:
                        raise TimeExitWorkerError("close_order_cancel_readback_invalid")
                    raw_status = str(order_row.get("status") or order_row.get("orderStatus") or "").upper()
                    status = {
                        "ORDER_FILLED": "FILLED",
                        "ORDER_PARTIALLY_FILLED": "PARTIALLY_FILLED",
                        "ORDER_NEW": "NEW",
                        "ORDER_CANCELED": "CANCELED",
                        "ORDER_CANCELLED": "CANCELLED",
                        "ORDER_REJECTED": "REJECTED",
                    }.get(raw_status, raw_status)
                executed_value = next(
                    (order_row.get(name) for name in ("executedQty", "executedQuantity", "dealQuantity", "cumQty")
                     if order_row.get(name) not in (None, "")),
                    None,
                )
                try:
                    executed = Decimal(str(executed_value))
                except (InvalidOperation, TypeError, ValueError):
                    raise TimeExitWorkerError("close_order_executed_quantity_invalid")
                if not executed.is_finite() or executed < 0:
                    raise TimeExitWorkerError("close_order_executed_quantity_invalid")
                exchange_order_id = str(order_row.get("orderId") or order_row.get("orderID") or "") or None
                ledger.reconcile(
                    position_key=key,
                    exchange_status=status,
                    executed_quantity=executed,
                    exchange_order_id=exchange_order_id,
                )
            else:
                status = str(intent.get("exchange_status") or "").upper()
                executed = Decimal(str(intent.get("executed_quantity") or "0"))

            position_payload = await client.get_positions(symbol=symbol, side=side)
            position_rows = position_payload.get("data") if isinstance(position_payload, Mapping) else None
            if not isinstance(position_rows, list):
                raise TimeExitWorkerError("position_readback_invalid")
            if position_rows:
                matches = [
                    row for row in position_rows
                    if isinstance(row, Mapping)
                    and str(row.get("symbol") or "").upper() == symbol
                    and str(row.get("side") or "").upper() == side
                ]
                if len(matches) != 1:
                    raise TimeExitWorkerError("position_readback_ambiguous")
                try:
                    position_qty = Decimal(str(matches[0].get("position")))
                    available_qty = Decimal(str(matches[0].get("available")))
                except (InvalidOperation, TypeError, ValueError):
                    raise TimeExitWorkerError("position_quantity_invalid")
            else:
                position_qty = Decimal("0")
                available_qty = Decimal("0")
            if not position_qty.is_finite() or not available_qty.is_finite() or position_qty < 0 or available_qty < 0:
                raise TimeExitWorkerError("position_quantity_invalid")
            if position_qty != 0 or available_qty != 0:
                if executed > 0 and position_qty > 0 and available_qty == position_qty:
                    try:
                        resized = await resize_owned_protection_for_remainder(
                            client=client, candidate=candidate,
                            remaining_quantity=position_qty,
                        )
                        metadata["protection"] = {
                            **dict(protection),
                            "stop_loss_order_id": resized["stop_loss_order_id"],
                            "take_profit_order_id": resized["take_profit_order_id"],
                        }
                        metadata["remaining_quantity"] = resized["remaining_quantity"]
                        metadata["remainder_protection_verified"] = True
                        metadata["remainder_protection_verified_at_ms"] = int(datetime.now(timezone.utc).timestamp() * 1000)
                        ledger.update_recovery_metadata(
                            position_key=key, recovery_metadata=metadata,
                        )
                        outcomes.append({
                            "position_key": key,
                            "state": "PARTIAL_PROTECTION_VERIFIED",
                            "remaining_quantity": resized["remaining_quantity"],
                            "protection_coverage_verified": True,
                            "protection": resized,
                        })
                        continue
                    except Exception as exc:
                        outcomes.append({
                            "position_key": key,
                            "state": "PARTIAL_RECOVERY_REQUIRED",
                            "remaining_quantity": str(position_qty),
                            "protection_coverage_verified": False,
                            "reason": f"remainder_protection_resize_unverified:{type(exc).__name__}",
                        })
                        continue
                outcomes.append({
                    "position_key": key,
                    "state": "PARTIAL_RECOVERY_REQUIRED" if executed > 0 else "PENDING_POSITION_OPEN",
                    "remaining_quantity": str(position_qty),
                    "protection_orders_left_untouched": True,
                    "protection_coverage_verified": False,
                })
                continue
            requested = Decimal(str(intent.get("requested_quantity") or "0"))
            if status != "FILLED" or executed != requested:
                outcomes.append({
                    "position_key": key,
                    "state": "FLAT_BUT_CLOSE_FILL_UNPROVEN",
                    "protection_orders_left_untouched": True,
                })
                continue
            await cancel_owned_protection_after_flat(client=client, candidate=candidate)
            ledger.verify_flat(
                position_key=key,
                exchange_order_status="FILLED",
                executed_quantity=executed,
                position_quantity=position_qty,
                available_quantity=available_qty,
                active_protection_order_count=0,
            )
            outcomes.append({"position_key": key, "state": "VERIFIED"})
        except Exception as exc:
            outcomes.append({
                "position_key": key,
                "state": "RECOVERY_UNAVAILABLE",
                "reason": type(exc).__name__,
            })
    return {
        "status": "completed",
        "mode": "PERSISTED_TIME_EXIT_INTENT_RECOVERY",
        "pending_seen": len(pending),
        "verified": sum(item.get("state") == "VERIFIED" for item in outcomes),
        "outcomes": outcomes,
        "close_order_resubmissions": 0,
    }


async def owned_time_exit_recovery_background_worker(
    *,
    client_factory: Callable[[], Any],
    ledger: Any,
    enabled: Callable[[], bool],
    interval_seconds: int = 60,
) -> None:
    """Recover durable close intents only; never submit or resize a close."""
    if isinstance(interval_seconds, bool) or not 10 <= interval_seconds <= 3600:
        raise ValueError("invalid_time_exit_recovery_interval")
    while True:
        client = None
        try:
            if enabled():
                client = client_factory()
                result = await recover_pending_time_exit_intents(client=client, ledger=ledger)
                logger.info(
                    "OWNED_TIME_EXIT_RECOVERY status=%s pending=%s verified=%s",
                    result.get("status"), result.get("pending_seen"), result.get("verified"),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("OWNED_TIME_EXIT_RECOVERY_FAILED error=%s", type(exc).__name__)
        finally:
            if client is not None:
                close = getattr(client, "aclose", None)
                if close is not None:
                    try:
                        await close()
                    except Exception:
                        logger.warning("OWNED_TIME_EXIT_RECOVERY_CLIENT_CLOSE_FAILED")
        await asyncio.sleep(interval_seconds)
