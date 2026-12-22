"""Serialized staged net-profit executor.

The worker is opt-in and must be called by the live cycle only when its
explicit feature flag is enabled. It never retries an ambiguous close or a
TP/SL resize. A stage is VERIFIED only after position, available quantity,
and both fixed protection legs read back at the exact remaining quantity.
"""
from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from app.staged_profit_ledger import SQLiteStagedProfitLedger, StagedProfitLifecycleError


class StagedProfitExecutionError(RuntimeError):
    """A staged close could not be safely submitted or reconciled."""


def _decimal(value: Any, field: str, *, allow_zero: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise StagedProfitExecutionError(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise StagedProfitExecutionError(f"invalid_{field}") from None
    if not result.is_finite() or result < 0 or (not allow_zero and result == 0):
        raise StagedProfitExecutionError(f"invalid_{field}")
    return result


def _submission_gate_open(callback: Callable[[], bool] | None) -> bool:
    if callback is None:
        return True
    try:
        return bool(callback())
    except Exception:
        return False


def _client_id(position_key: str, stage: str) -> str:
    digest = hashlib.sha256(f"{position_key}|{stage}".encode("utf-8")).hexdigest()[:24]
    return f"samer-sp-{stage.lower()}-{digest}"[:36]


def _data(payload: Any) -> Any:
    if not isinstance(payload, Mapping):
        return None
    return payload.get("data")


def _position_row(payload: Any, *, symbol: str, side: str) -> Mapping[str, Any]:
    rows = _data(payload)
    if not isinstance(rows, list):
        raise StagedProfitExecutionError("position_snapshot_invalid")
    matches = [
        row for row in rows
        if isinstance(row, Mapping)
        and str(row.get("symbol", "")).upper() == symbol.upper()
        and str(row.get("side", "")).upper() == side.upper()
    ]
    if len(matches) != 1:
        raise StagedProfitExecutionError("position_snapshot_missing_or_ambiguous")
    return matches[0]


def _protection_legs(
    payload: Any, *, symbol: str, side: str, require_full_position: bool = False,
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    rows = _data(payload)
    if not isinstance(rows, list):
        raise StagedProfitExecutionError("tpsl_snapshot_invalid")
    close_side = "SELL" if side.upper() == "LONG" else "BUY"
    matching = [
        row for row in rows
        if isinstance(row, Mapping)
        and str(row.get("symbol", "")).upper() == symbol.upper()
        and str(row.get("positionSide", "")).upper() == side.upper()
        and str(row.get("side", "")).upper() == close_side
        and str(row.get("status", "")).upper() == "ORDER_NEW"
        and str(row.get("stopType", "FIXED_STOP")).upper() == "FIXED_STOP"
    ]
    stops = [row for row in matching if str(row.get("stopOrderType", "")).upper() == "STOP_LOSS"]
    targets = [row for row in matching if str(row.get("stopOrderType", "")).upper() == "TAKE_PROFIT"]
    if len(stops) != 1 or len(targets) != 1:
        raise StagedProfitExecutionError("active_fixed_tpsl_not_unique")
    stop, target = stops[0], targets[0]
    for leg in (stop, target):
        if not str(leg.get("orderId") or "").strip() or not str(leg.get("clientOrderId") or "").strip():
            raise StagedProfitExecutionError("tpsl_exchange_identity_missing")
        _decimal(leg.get("stopPrice"), "tpsl_stop_price")
        _decimal(leg.get("origQty"), "tpsl_quantity", allow_zero=True)
        if require_full_position and _decimal(leg.get("origQty"), "tpsl_quantity", allow_zero=True) != 0:
            raise StagedProfitExecutionError("pre_close_tpsl_must_be_full_position_dynamic")
        if str(leg.get("triggerBy") or "CONTRACT_PRICE").upper() not in {"MARK_PRICE", "CONTRACT_PRICE"}:
            raise StagedProfitExecutionError("invalid_tpsl_trigger")
    return stop, target


def _assert_protection_identities(
    record: Mapping[str, Any],
    stop: Mapping[str, Any],
    target: Mapping[str, Any],
) -> None:
    expected = (
        str(record.get("pre_close_stop_order_id") or ""),
        str(record.get("pre_close_stop_client_order_id") or ""),
        str(record.get("pre_close_take_profit_order_id") or ""),
        str(record.get("pre_close_take_profit_client_order_id") or ""),
    )
    actual = (
        str(stop.get("orderId") or ""),
        str(stop.get("clientOrderId") or ""),
        str(target.get("orderId") or ""),
        str(target.get("clientOrderId") or ""),
    )
    if not all(expected) or actual != expected:
        raise StagedProfitExecutionError("staged_protection_identity_changed_or_unbound")


async def _verify_protection_readback(
    *, client: Any, symbol: str, side: str, expected_quantity: Decimal,
    stop_price: Decimal | None = None, take_profit_price: Decimal | None = None,
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    position_payload = await client.get_positions(symbol=symbol, side=side)
    position = _position_row(position_payload, symbol=symbol, side=side)
    actual = _decimal(position.get("position"), "position_quantity")
    available = _decimal(position.get("available"), "available_quantity", allow_zero=True)
    mark = _decimal(position.get("markPrice"), "mark_price")
    if actual != expected_quantity or available != expected_quantity:
        raise StagedProfitExecutionError("post_close_position_quantity_mismatch")

    orders_payload = await client.list_open_algo_orders(symbol=symbol)
    stop, target = _protection_legs(orders_payload, symbol=symbol, side=side)
    stop_price_readback = _decimal(stop.get("stopPrice"), "stop_price")
    target_price_readback = _decimal(target.get("stopPrice"), "take_profit_price")
    if side == "LONG" and not stop_price_readback < mark < target_price_readback:
        raise StagedProfitExecutionError("post_close_protection_does_not_bracket_mark")
    if side == "SHORT" and not target_price_readback < mark < stop_price_readback:
        raise StagedProfitExecutionError("post_close_protection_does_not_bracket_mark")
    stop_qty = _decimal(stop.get("origQty"), "stop_quantity", allow_zero=True)
    target_qty = _decimal(target.get("origQty"), "take_profit_quantity", allow_zero=True)
    if stop_qty != expected_quantity or target_qty != expected_quantity:
        raise StagedProfitExecutionError("post_close_tpsl_quantity_mismatch")
    if stop_price is not None and _decimal(stop.get("stopPrice"), "stop_price") != stop_price:
        raise StagedProfitExecutionError("post_close_stop_price_mismatch")
    if take_profit_price is not None and _decimal(target.get("stopPrice"), "take_profit_price") != take_profit_price:
        raise StagedProfitExecutionError("post_close_take_profit_price_mismatch")
    return stop, target


async def _resize_and_verify_protection(
    *, client: Any, ledger: SQLiteStagedProfitLedger,
    record: Mapping[str, Any], expected_quantity: Decimal,
    partial: bool,
    protection_metadata_writer: Callable[[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any], Decimal], None] | None = None,
) -> dict[str, Any]:
    symbol = str(record["symbol"]).upper()
    side = str(record["position_side"]).upper()
    position_payload = await client.get_positions(symbol=symbol, side=side)
    position = _position_row(position_payload, symbol=symbol, side=side)
    actual = _decimal(position.get("position"), "position_quantity")
    available = _decimal(position.get("available"), "available_quantity", allow_zero=True)
    mark = _decimal(position.get("markPrice"), "mark_price")
    if actual != expected_quantity or available != expected_quantity:
        raise StagedProfitExecutionError("post_close_position_quantity_mismatch")

    orders_payload = await client.list_open_algo_orders(symbol=symbol)
    stop, target = _protection_legs(orders_payload, symbol=symbol, side=side)
    _assert_protection_identities(record, stop, target)
    stop_price = _decimal(stop.get("stopPrice"), "stop_price")
    target_price = _decimal(target.get("stopPrice"), "take_profit_price")
    stop_trigger = str(stop.get("triggerBy") or "CONTRACT_PRICE").upper()
    target_trigger = str(target.get("triggerBy") or "CONTRACT_PRICE").upper()
    if side == "LONG" and not stop_price < mark < target_price:
        raise StagedProfitExecutionError("post_close_protection_does_not_bracket_mark")
    if side == "SHORT" and not target_price < mark < stop_price:
        raise StagedProfitExecutionError("post_close_protection_does_not_bracket_mark")
    stop_qty = _decimal(stop.get("origQty"), "stop_quantity", allow_zero=True)
    target_qty = _decimal(target.get("origQty"), "take_profit_quantity", allow_zero=True)

    # If both legs already have the exact new quantity, no mutation is needed.
    if stop_qty != expected_quantity or target_qty != expected_quantity:
        await client.set_trading_stop(
            symbol=symbol, side=side,
            stop_loss=format(stop_price, "f"),
            take_profit=format(target_price, "f"),
            sl_trigger_by=stop_trigger, tp_trigger_by=target_trigger,
            sl_size=format(expected_quantity, "f"),
            tp_size=format(expected_quantity, "f"),
        )

    verified_stop, verified_target = await _verify_protection_readback(
        client=client, symbol=symbol, side=side,
        expected_quantity=expected_quantity,
        stop_price=stop_price, take_profit_price=target_price,
    )
    if protection_metadata_writer is not None:
        protection_metadata_writer(record, verified_stop, verified_target, expected_quantity)
    if partial:
        verified = ledger.verify_partial_fill_protection(
            position_key=str(record["position_key"]), stage=str(record["stage"]),
            position_quantity=actual, available_quantity=available,
            stop_protection_quantity=expected_quantity,
            take_profit_protection_quantity=expected_quantity,
        )
    else:
        verified = ledger.verify_filled_stage(
            position_key=str(record["position_key"]), stage=str(record["stage"]),
            position_quantity=actual, available_quantity=available,
            stop_protection_quantity=expected_quantity,
            take_profit_protection_quantity=expected_quantity,
        )
    return {
        "status": verified["state"],
        "symbol": symbol, "side": side,
        "remaining_quantity": format(expected_quantity, "f"),
        "stop_loss_price": format(stop_price, "f"),
        "take_profit_price": format(target_price, "f"),
        "both_protection_legs_verified": True,
    }


def _order_data(payload: Any) -> Mapping[str, Any]:
    data = _data(payload)
    if isinstance(data, Mapping):
        return data
    if isinstance(payload, Mapping) and any(k in payload for k in ("status", "executedQty", "orderId")):
        return payload
    raise StagedProfitExecutionError("exchange_order_lookup_invalid")


async def _reconcile_record(
    *, client: Any, ledger: SQLiteStagedProfitLedger,
    record: Mapping[str, Any],
    protection_metadata_writer: Callable[[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any], Decimal], None] | None = None,
) -> dict[str, Any]:
    state = str(record.get("state", "")).upper()
    position_key = str(record["position_key"])
    stage = str(record["stage"])
    symbol = str(record["symbol"]).upper()
    side = str(record["position_side"]).upper()
    requested = _decimal(record["requested_quantity"], "requested_quantity")
    expected_remaining = _decimal(record["expected_remaining_quantity"], "expected_remaining_quantity")

    if state == "PROTECTION_RESIZE_PENDING_READBACK":
        try:
            return await _resize_readback_only(client=client, ledger=ledger, record=record, partial=False, protection_metadata_writer=protection_metadata_writer)
        except Exception as exc:
            return {"status": "PENDING_PROTECTION", "symbol": symbol, "side": side, "reason": type(exc).__name__}
    if state == "PARTIALLY_FILLED" and str(record.get("detail") or "").startswith((
        "partial_protection_resize_attempted", "partial_fill_protected",
    )):
        try:
            return await _resize_readback_only(client=client, ledger=ledger, record=record, partial=True, protection_metadata_writer=protection_metadata_writer)
        except Exception as exc:
            return {"status": "PARTIAL_FILL_PROTECTION_PENDING", "symbol": symbol, "side": side, "reason": type(exc).__name__}

    client_order_id = str(record["client_order_id"])
    try:
        lookup = await client.get_close_order_v1(symbol=symbol, orig_client_order_id=client_order_id)
        order = _order_data(lookup)
    except Exception as exc:
        return {"status": "UNRESOLVED", "symbol": symbol, "side": side, "reason": f"order_lookup:{type(exc).__name__}"}

    returned_symbol = str(order.get("symbol") or "").strip().upper()
    returned_client_id = str(order.get("clientOrderId") or order.get("origClientOrderId") or "").strip()
    if returned_symbol != symbol or returned_client_id != client_order_id:
        return {"status": "UNRESOLVED", "symbol": symbol, "side": side, "reason": "order_lookup_identity_mismatch"}
    exchange_order_id = str(order.get("orderId") or record.get("exchange_order_id") or "").strip() or None
    exchange_status = str(order.get("status") or "").upper()
    executed_raw = order.get("executedQty", order.get("executeQty"))
    if executed_raw is None:
        return {"status": "UNRESOLVED", "symbol": symbol, "side": side, "reason": "executed_quantity_missing"}
    try:
        if exchange_status == "EXPIRED":
            exchange_status = "CANCELLED"
        executed_value = _decimal(executed_raw, "executed_quantity", allow_zero=True)
        if exchange_status in {"NEW", "PARTIALLY_FILLED"}:
            try:
                await client.cancel_close_order_v1(
                    symbol=symbol, orig_client_order_id=client_order_id,
                )
            except Exception:
                # The cancel response is not authoritative; only the next
                # V1 order read can establish whether the remainder is terminal.
                pass
            try:
                final_lookup = await client.get_close_order_v1(
                    symbol=symbol, orig_client_order_id=client_order_id,
                )
                final_order = _order_data(final_lookup)
            except Exception as exc:
                return {
                    "status": "UNRESOLVED", "symbol": symbol, "side": side,
                    "reason": f"post_cancel_order_lookup:{type(exc).__name__}",
                }
            final_symbol = str(final_order.get("symbol") or "").strip().upper()
            final_client_id = str(final_order.get("clientOrderId") or final_order.get("origClientOrderId") or "").strip()
            if final_symbol != symbol or final_client_id != client_order_id:
                return {"status": "UNRESOLVED", "symbol": symbol, "side": side, "reason": "post_cancel_order_identity_mismatch"}
            final_status = str(final_order.get("status") or "").upper()
            if not final_status:
                return {"status": "UNRESOLVED", "symbol": symbol, "side": side, "reason": "post_cancel_order_status_missing"}
            final_executed = final_order.get("executedQty", final_order.get("executeQty"))
            if final_executed is None:
                return {
                    "status": "UNRESOLVED", "symbol": symbol, "side": side,
                    "reason": "post_cancel_executed_quantity_missing",
                }
            if final_status in {"NEW", "PENDING", "PARTIALLY_FILLED"}:
                updated = ledger.reconcile(
                    position_key=position_key, stage=stage,
                    exchange_status=final_status,
                    executed_quantity=final_executed,
                    exchange_order_id=exchange_order_id,
                )
                return {
                    "status": "PARTIALLY_FILLED", "symbol": symbol, "side": side,
                    "executed_quantity": str(updated.get("executed_quantity", "0")),
                    "detail": "cancel_remainder_not_yet_terminal",
                }
            exchange_status = "CANCELLED" if final_status == "EXPIRED" else final_status
            executed_raw = final_executed
        if exchange_status == "EXPIRED":
            exchange_status = "CANCELLED"
        updated = ledger.reconcile(
            position_key=position_key, stage=stage,
            exchange_status=exchange_status, executed_quantity=executed_raw,
            exchange_order_id=exchange_order_id,
        )
    except Exception as exc:
        return {"status": "UNRESOLVED", "symbol": symbol, "side": side, "reason": f"ledger_reconcile:{type(exc).__name__}"}

    next_state = str(updated["state"])
    if next_state == "FILLED_PENDING_PROTECTION":
        try:
            updated = ledger.mark_protection_resize_attempted(position_key=position_key, stage=stage)
            return await _resize_and_verify_protection(
                client=client, ledger=ledger, record=updated,
                expected_quantity=expected_remaining, partial=False,
                protection_metadata_writer=protection_metadata_writer,
            )
        except Exception as exc:
            return {"status": "PENDING_PROTECTION", "symbol": symbol, "side": side, "reason": type(exc).__name__}
    if next_state == "PARTIALLY_FILLED":
        status = exchange_status
        if status in {"CANCELED", "CANCELLED", "EXPIRED", "REJECTED", "FILLED"}:
            detail = str(updated.get("detail") or "")
            if detail.startswith("partial_protection_resize_attempted"):
                try:
                    return await _resize_readback_only(client=client, ledger=ledger, record=updated, partial=True, protection_metadata_writer=protection_metadata_writer)
                except Exception as exc:
                    return {"status": "PARTIAL_FILL_PROTECTION_PENDING", "symbol": symbol, "side": side, "reason": type(exc).__name__}
            try:
                pre_close = requested + expected_remaining
                remaining = pre_close - _decimal(updated["executed_quantity"], "executed_quantity", allow_zero=True)
                if remaining <= 0:
                    return {"status": "PARTIAL_FILL_POSITION_CLOSED", "symbol": symbol, "side": side}
                updated = ledger.mark_partial_protection_resize_attempted(position_key=position_key, stage=stage)
                return await _resize_and_verify_protection(
                    client=client, ledger=ledger, record=updated,
                    expected_quantity=remaining, partial=True,
                    protection_metadata_writer=protection_metadata_writer,
                )
            except Exception as exc:
                return {"status": "PARTIAL_FILL_PROTECTION_PENDING", "symbol": symbol, "side": side, "reason": type(exc).__name__}
    return {
        "status": next_state, "symbol": symbol, "side": side,
        "executed_quantity": str(updated.get("executed_quantity", "0")),
    }


async def _resize_readback_only(
    *, client: Any, ledger: SQLiteStagedProfitLedger,
    record: Mapping[str, Any], partial: bool,
    protection_metadata_writer: Callable[[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any], Decimal], None] | None = None,
) -> dict[str, Any]:
    symbol = str(record["symbol"]).upper()
    side = str(record["position_side"]).upper()
    requested = _decimal(record["requested_quantity"], "requested_quantity")
    planned_remaining = _decimal(record["expected_remaining_quantity"], "expected_remaining_quantity")
    expected = planned_remaining
    if partial:
        expected = requested + planned_remaining - _decimal(
            record["executed_quantity"], "executed_quantity", allow_zero=True
        )
    verified_stop, verified_target = await _verify_protection_readback(
        client=client, symbol=symbol, side=side, expected_quantity=expected,
    )
    stop_qty = _decimal(verified_stop.get("origQty"), "stop_quantity", allow_zero=True)
    tp_qty = _decimal(verified_target.get("origQty"), "take_profit_quantity", allow_zero=True)
    if protection_metadata_writer is not None:
        # The exchange may have replaced both plan-order IDs before a process
        # restart. The writer CAS-checks the recorded pre-close IDs in both
        # durable tables before accepting the unique, exact-size readback IDs.
        protection_metadata_writer(record, verified_stop, verified_target, expected)
    else:
        _assert_protection_identities(record, verified_stop, verified_target)
    if partial:
        verified = ledger.verify_partial_fill_protection(
            position_key=str(record["position_key"]), stage=str(record["stage"]),
            position_quantity=expected, available_quantity=expected,
            stop_protection_quantity=stop_qty, take_profit_protection_quantity=tp_qty,
        )
    else:
        verified = ledger.verify_filled_stage(
            position_key=str(record["position_key"]), stage=str(record["stage"]),
            position_quantity=expected, available_quantity=expected,
            stop_protection_quantity=stop_qty, take_profit_protection_quantity=tp_qty,
        )
    return {
        "status": verified["state"], "symbol": symbol, "side": side,
        "remaining_quantity": format(expected, "f"),
        "both_protection_legs_verified": True,
        "readback_only": True,
    }


async def run_staged_profit_taking_cycle(
    *,
    audit_reader: Callable[[], Awaitable[dict[str, Any]]],
    client_factory: Callable[[], Any],
    ledger: SQLiteStagedProfitLedger,
    submit_lock: Any,
    protection_metadata_writer: Callable[[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any], Decimal], None] | None = None,
    submission_allowed: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Reconcile existing stage intents, then submit at most one stage per position."""
    client = client_factory()
    results: list[dict[str, Any]] = []
    try:
        pending = ledger.list_pending(limit=500)
        pending_keys = {(str(row["position_key"]), str(row["stage"])) for row in pending}
        for record in pending:
            async with submit_lock:
                results.append(await _reconcile_record(
                    client=client, ledger=ledger, record=record,
                    protection_metadata_writer=protection_metadata_writer,
                ))

        pending_position_keys = {
            str(row["position_key"]) for row in ledger.list_pending(limit=500)
        }
        # Reconcile existing intents before depending on a fresh market/account
        # audit. A failed audit must never prevent an already-submitted close
        # from being found, cancelled, or protected.
        try:
            if submission_allowed is not None and not submission_allowed():
                audit = {
                    "mode": "READ_ONLY_STAGED_PROFIT_LIFECYCLE_AUDIT",
                    "live_order_submission": False,
                    "positions_closed": False,
                    "results": [],
                }
            else:
                audit = await audit_reader()
        except Exception as audit_exc:
            return {
                "mode": "STAGED_NET_PROFIT_TAKING",
                "audit_unavailable": True,
                "audit_error": type(audit_exc).__name__,
                "candidates": 0,
                "verified": sum(item.get("status") == "VERIFIED" for item in results),
                "partial_fills": sum(item.get("status") == "PARTIALLY_FILLED" for item in results),
                "pending_protection": sum(item.get("status") in {"PENDING_PROTECTION", "PARTIAL_FILL_PROTECTION_PENDING"} for item in results),
                "ambiguous": sum(item.get("status") == "AMBIGUOUS" for item in results),
                "skipped": sum(item.get("status") == "SKIPPED" for item in results),
                "results": results,
                "live_close_submissions": 0,
            }
        if (
            not isinstance(audit, Mapping)
            or audit.get("mode") != "READ_ONLY_STAGED_PROFIT_LIFECYCLE_AUDIT"
            or audit.get("live_order_submission") is not False
            or audit.get("positions_closed") is not False
            or not isinstance(audit.get("results"), list)
        ):
            return {
                "mode": "STAGED_NET_PROFIT_TAKING",
                "audit_unavailable": True,
                "audit_error": "staged_profit_audit_contract_invalid",
                "candidates": 0,
                "verified": sum(item.get("status") == "VERIFIED" for item in results),
                "partial_fills": sum(item.get("status") == "PARTIALLY_FILLED" for item in results),
                "pending_protection": sum(item.get("status") in {"PENDING_PROTECTION", "PARTIAL_FILL_PROTECTION_PENDING"} for item in results),
                "ambiguous": sum(item.get("status") == "AMBIGUOUS" for item in results),
                "results": results,
                "live_close_submissions": 0,
            }
        for candidate in audit["results"]:
            if not isinstance(candidate, Mapping) or candidate.get("status") != "MAPPED":
                continue
            if (
                candidate.get("trade_history_verified") is not True
                or candidate.get("funding_attribution_verified") is not True
                or candidate.get("net_profit_accounting_verified") is not True
                or candidate.get("available_quantity_matches") is not True
            ):
                continue
            plan = candidate.get("profit_stage_plan")
            if not isinstance(plan, Mapping) or plan.get("action") != "PARTIAL_CLOSE":
                continue
            position_key = str(candidate.get("position_key") or "").strip()
            symbol = str(candidate.get("symbol") or "").upper()
            side = str(candidate.get("position_side") or "").upper()
            stage = str(plan.get("stage") or "").upper()
            if not position_key or not symbol or side not in {"LONG", "SHORT"} or stage not in {"P1", "P2", "P3"}:
                continue
            if position_key in pending_position_keys or (position_key, stage) in pending_keys:
                continue
            if ledger.get(position_key, stage) is not None:
                continue

            requested = _decimal(plan.get("close_quantity"), "stage_close_quantity")
            expected_remaining = _decimal(plan.get("expected_remaining_quantity"), "stage_remaining_quantity")
            audit_quantity = _decimal(candidate.get("exchange_contracts"), "audit_position_quantity")
            audit_available = _decimal(candidate.get("available_contracts"), "audit_available_quantity")
            if audit_quantity != audit_available:
                continue
            client_id = _client_id(position_key, stage)

            async with submit_lock:
                try:
                    if not _submission_gate_open(submission_allowed):
                        results.append({"status": "SKIPPED", "symbol": symbol, "side": side, "reason": "live_submission_gate_closed"})
                        continue
                    # Re-run the read-only net-PnL audit under the global lock so
                    # a stale threshold cannot authorize a close after costs or
                    # mark price have changed.
                    fresh_audit = await audit_reader()
                    if (
                        not isinstance(fresh_audit, Mapping)
                        or fresh_audit.get("mode") != "READ_ONLY_STAGED_PROFIT_LIFECYCLE_AUDIT"
                        or not isinstance(fresh_audit.get("results"), list)
                    ):
                        raise StagedProfitExecutionError("fresh_staged_profit_audit_invalid")
                    fresh_matches = [
                        item for item in fresh_audit["results"]
                        if isinstance(item, Mapping)
                        and item.get("status") == "MAPPED"
                        and str(item.get("position_key") or "") == position_key
                    ]
                    if len(fresh_matches) != 1:
                        results.append({"status": "SKIPPED", "symbol": symbol, "side": side, "reason": "fresh_position_audit_missing_or_ambiguous"})
                        continue
                    fresh_candidate = fresh_matches[0]
                    fresh_plan = fresh_candidate.get("profit_stage_plan")
                    if (
                        fresh_candidate.get("trade_history_verified") is not True
                        or fresh_candidate.get("funding_attribution_verified") is not True
                        or fresh_candidate.get("net_profit_accounting_verified") is not True
                        or fresh_candidate.get("available_quantity_matches") is not True
                        or not isinstance(fresh_plan, Mapping)
                        or fresh_plan.get("action") != "PARTIAL_CLOSE"
                        or str(fresh_plan.get("stage") or "").upper() != stage
                        or str(fresh_plan.get("close_quantity")) != format(requested, "f")
                        or str(fresh_plan.get("expected_remaining_quantity")) != format(expected_remaining, "f")
                    ):
                        results.append({"status": "SKIPPED", "symbol": symbol, "side": side, "reason": "fresh_net_profit_stage_no_longer_eligible"})
                        continue
                    candidate = fresh_candidate
                    audit_quantity = _decimal(candidate.get("exchange_contracts"), "fresh_audit_position_quantity")
                    audit_available = _decimal(candidate.get("available_contracts"), "fresh_audit_available_quantity")
                    if audit_quantity != audit_available:
                        continue

                    # Fresh exchange position and both TP/SL legs are checked
                    # under the same global lock immediately before submission.
                    position_payload = await client.get_positions(symbol=symbol, side=side)
                    position = _position_row(position_payload, symbol=symbol, side=side)
                    live_quantity = _decimal(position.get("position"), "live_position_quantity")
                    live_available = _decimal(position.get("available"), "live_available_quantity")
                    live_mark = _decimal(position.get("markPrice"), "live_mark_price")
                    if live_quantity != audit_quantity or live_available != audit_quantity:
                        results.append({"status": "SKIPPED", "symbol": symbol, "side": side, "reason": "position_changed_since_audit"})
                        continue

                    tpsl_payload = await client.list_open_algo_orders(symbol=symbol)
                    stop, target = _protection_legs(
                        tpsl_payload, symbol=symbol, side=side, require_full_position=True,
                    )
                    saved_protection = fresh_candidate.get("protection")
                    if not isinstance(saved_protection, Mapping):
                        raise StagedProfitExecutionError("saved_protection_identity_missing")
                    if (
                        str(stop.get("orderId") or "") != str(saved_protection.get("stop_loss_order_id") or "")
                        or str(stop.get("clientOrderId") or "") != str(saved_protection.get("stop_loss_client_order_id") or "")
                        or str(target.get("orderId") or "") != str(saved_protection.get("take_profit_order_id") or "")
                        or str(target.get("clientOrderId") or "") != str(saved_protection.get("take_profit_client_order_id") or "")
                    ):
                        raise StagedProfitExecutionError("saved_protection_identity_changed")
                    algo_rows = _data(tpsl_payload)
                    known_protection_ids = {
                        str(stop.get("orderId") or ""), str(target.get("orderId") or ""),
                    }
                    if any(
                        isinstance(row, Mapping)
                        and str(row.get("symbol") or "").upper() == symbol
                        and str(row.get("positionSide") or "").upper() == side
                        and str(row.get("status") or "").upper() == "ORDER_NEW"
                        and str(row.get("orderId") or "") not in known_protection_ids
                        for row in algo_rows
                    ):
                        raise StagedProfitExecutionError("unrecognized_active_algo_order")
                    stop_price = _decimal(stop.get("stopPrice"), "stop_price")
                    target_price = _decimal(target.get("stopPrice"), "take_profit_price")
                    if side == "LONG" and not stop_price < live_mark < target_price:
                        raise StagedProfitExecutionError("pre_close_protection_does_not_bracket_mark")
                    if side == "SHORT" and not target_price < live_mark < stop_price:
                        raise StagedProfitExecutionError("pre_close_protection_does_not_bracket_mark")
                    regular_payload = await client.list_open_orders(symbol=symbol)
                    regular_rows = _data(regular_payload)
                    if not isinstance(regular_rows, list):
                        raise StagedProfitExecutionError("open_order_snapshot_invalid")
                    if any(
                        isinstance(row, Mapping)
                        and str(row.get("symbol", "")).upper() == symbol
                        for row in regular_rows
                    ):
                        results.append({"status": "SKIPPED", "symbol": symbol, "side": side, "reason": "existing_regular_order_on_symbol"})
                        continue

                    if protection_metadata_writer is None:
                        results.append({
                            "status": "SKIPPED", "symbol": symbol, "side": side,
                            "reason": "durable_protection_metadata_writer_required",
                        })
                        continue

                    # Persist the unique intent before the only close submission.
                    intent = ledger.register_submission(
                        position_key=position_key, stage=stage, symbol=symbol,
                        position_side=side, client_order_id=client_id,
                        requested_quantity=requested,
                        expected_remaining_quantity=expected_remaining,
                        pre_close_stop_order_id=str(saved_protection.get("stop_loss_order_id") or ""),
                        pre_close_stop_client_order_id=str(saved_protection.get("stop_loss_client_order_id") or ""),
                        pre_close_take_profit_order_id=str(saved_protection.get("take_profit_order_id") or ""),
                        pre_close_take_profit_client_order_id=str(saved_protection.get("take_profit_client_order_id") or ""),
                    )
                    if intent.get("submission_claimed") is not True:
                        results.append({
                            "status": "SKIPPED", "symbol": symbol, "side": side,
                            "reason": "stage_submission_already_claimed_or_requires_reconciliation",
                        })
                        continue
                    if submission_allowed is not None and not submission_allowed():
                        ledger.release_unsubmitted_submission(
                            position_key=position_key, stage=stage,
                            client_order_id=client_id,
                        )
                        results.append({"status": "SKIPPED", "symbol": symbol, "side": side, "reason": "live_submission_gate_closed_before_exchange_write"})
                        continue
                    try:
                        submitted = await client.create_close_order_v1(
                            symbol=symbol, position_side=side,
                            quantity=requested, new_client_order_id=client_id,
                        )
                    except Exception as submit_exc:
                        ledger.mark_ambiguous(
                            position_key=position_key, stage=stage,
                            detail=f"close_submission:{type(submit_exc).__name__}",
                        )
                        results.append({"status": "AMBIGUOUS", "symbol": symbol, "side": side, "reason": type(submit_exc).__name__})
                        continue
                    submitted_data = _order_data(submitted)
                    submitted_client_id = str(submitted_data.get("clientOrderId") or client_id)
                    submitted_order_id = str(submitted_data.get("orderId") or "").strip()
                    if submitted_client_id != client_id or not submitted_order_id:
                        ledger.mark_ambiguous(
                            position_key=position_key, stage=stage,
                            detail="submission_response_identity_missing_or_mismatch",
                        )
                        results.append({"status": "AMBIGUOUS", "symbol": symbol, "side": side, "reason": "submission_identity_mismatch"})
                        continue
                    ledger.mark_acknowledged(
                        position_key=position_key, stage=stage,
                        exchange_order_id=submitted_order_id,
                    )
                    # Query exchange truth after ACK. Never infer a fill from ACK.
                    try:
                        lookup = await client.get_close_order_v1(symbol=symbol, orig_client_order_id=client_id)
                        order = _order_data(lookup)
                    except Exception as lookup_exc:
                        ledger.mark_ambiguous(
                            position_key=position_key, stage=stage,
                            detail=f"post_submit_lookup:{type(lookup_exc).__name__}",
                        )
                        results.append({"status": "AMBIGUOUS", "symbol": symbol, "side": side, "reason": "post_submit_order_lookup_failed"})
                        continue
                    updated = ledger.reconcile(
                        position_key=position_key, stage=stage,
                        exchange_status=str(order.get("status") or ""),
                        executed_quantity=order.get("executedQty", order.get("executeQty")),
                        exchange_order_id=str(order.get("orderId") or submitted_order_id),
                    )
                    if updated["state"] == "FILLED_PENDING_PROTECTION":
                        updated = ledger.mark_protection_resize_attempted(
                            position_key=position_key, stage=stage,
                        )
                        try:
                            result = await _resize_and_verify_protection(
                                client=client, ledger=ledger, record=updated,
                                expected_quantity=expected_remaining, partial=False,
                                protection_metadata_writer=protection_metadata_writer,
                            )
                        except Exception as protection_exc:
                            result = {
                                "status": "PENDING_PROTECTION", "symbol": symbol, "side": side,
                                "reason": type(protection_exc).__name__,
                            }
                        results.append(result)
                    elif updated["state"] in {"PARTIALLY_FILLED", "ACKNOWLEDGED"}:
                        results.append(await _reconcile_record(
                            client=client, ledger=ledger, record=updated,
                            protection_metadata_writer=protection_metadata_writer,
                        ))
                    else:
                        results.append({"status": updated["state"], "symbol": symbol, "side": side})
                except Exception as exc:
                    results.append({"status": "SKIPPED", "symbol": symbol, "side": side, "reason": type(exc).__name__})
    finally:
        close = getattr(client, "aclose", None)
        if callable(close):
            await close()

    return {
        "mode": "STAGED_NET_PROFIT_TAKING",
        "candidates": sum(
            isinstance(item, Mapping)
            and isinstance(item.get("profit_stage_plan"), Mapping)
            and item["profit_stage_plan"].get("action") == "PARTIAL_CLOSE"
            for item in audit["results"]
        ),
        "verified": sum(item.get("status") == "VERIFIED" for item in results),
        "partial_fills": sum(item.get("status") == "PARTIALLY_FILLED" for item in results),
        "pending_protection": sum(item.get("status") in {"PENDING_PROTECTION", "PARTIAL_FILL_PROTECTION_PENDING"} for item in results),
        "ambiguous": sum(item.get("status") == "AMBIGUOUS" for item in results),
        "skipped": sum(item.get("status") == "SKIPPED" for item in results),
        "results": results,
        "live_close_submissions": sum(
            item.get("status") in {"VERIFIED", "PARTIALLY_FILLED", "PENDING_PROTECTION", "AMBIGUOUS"}
            for item in results
        ),
    }
