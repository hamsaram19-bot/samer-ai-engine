"""Opt-in live adaptive profit-protection cycle with exchange readback."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Any

from app.adaptive_profit_protection import (
    AdaptiveProtectionError,
    amend_and_verify_adaptive_stop,
)


def _decimal(value: Any) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite() or result <= 0:
        raise ValueError("invalid_positive_quantity_or_price")
    return result


async def run_adaptive_profit_protection_cycle(
    *,
    audit_reader: Callable[[], Awaitable[dict[str, Any]]],
    positions_reader: Callable[[], Awaitable[Any]],
    protection_reader: Callable[[], Awaitable[dict[str, Any]]],
    contract_filters_reader: Callable[[str], Awaitable[Any]],
    client_factory: Callable[[], Any],
    submit_lock: asyncio.Lock,
    begin_intent: Callable[[str, str], bool],
    finish_intent: Callable[[str, str, str | None], None],
) -> dict[str, Any]:
    """Apply only UPDATE_PROTECTION stop tightenings from fresh verified audit.

    It never creates a new position, closes a position, or extends take-profit.
    All candidates are rechecked against current exchange snapshots immediately
    before exact-ID amendment. Uncertain outcomes are left AMBIGUOUS.
    """
    audit = await audit_reader()
    if not isinstance(audit, dict) or audit.get("mode") != "READ_ONLY_ADAPTIVE_AUDIT":
        raise AdaptiveProtectionError("adaptive_audit_contract_invalid")
    if audit.get("exchange_mutations") != 0:
        raise AdaptiveProtectionError("adaptive_audit_not_read_only")

    raw_positions = await positions_reader()
    if isinstance(raw_positions, Mapping):
        raw_positions = raw_positions.get("positions")
    if not isinstance(raw_positions, (list, tuple)):
        raise AdaptiveProtectionError("positions_snapshot_invalid")
    positions: dict[tuple[str, str], Any] = {}
    for position in raw_positions:
        symbol = str(getattr(position, "symbol", "") or "").upper()
        side = str(getattr(position, "side", "") or "").upper()
        key = (symbol, side)
        if not symbol or side not in {"LONG", "SHORT"} or key in positions:
            raise AdaptiveProtectionError("positions_snapshot_ambiguous")
        positions[key] = position

    protection = await protection_reader()
    if not isinstance(protection, Mapping) or not isinstance(protection.get("results"), list):
        raise AdaptiveProtectionError("protection_snapshot_invalid")
    protection_index: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for item in protection["results"]:
        if isinstance(item, Mapping):
            key = (str(item.get("symbol", "")).upper(), str(item.get("side", "")).upper())
            protection_index.setdefault(key, []).append(item)

    client = client_factory()
    results: list[dict[str, Any]] = []
    try:
        for candidate in audit.get("results", []):
            if not isinstance(candidate, Mapping) or candidate.get("action") != "UPDATE_PROTECTION":
                continue
            symbol = str(candidate.get("symbol", "")).upper()
            side = str(candidate.get("side", "")).upper()
            key = (symbol, side)
            position = positions.get(key)
            protection_rows = protection_index.get(key, [])
            if position is None or len(protection_rows) != 1:
                results.append({"symbol": symbol, "side": side, "status": "SKIPPED", "reason": "position_or_protection_ambiguous"})
                continue
            verified = protection_rows[0]
            if (
                verified.get("status") != "FULLY_PROTECTED"
                or verified.get("stop_loss_full_coverage_count") != 1
                or verified.get("take_profit_full_coverage_count") != 1
            ):
                results.append({"symbol": symbol, "side": side, "status": "SKIPPED", "reason": "both_legs_not_verified"})
                continue
            try:
                quantity = _decimal(getattr(position, "contracts", None))
                available = _decimal(getattr(position, "available_contracts", None))
                verified_quantity = _decimal(verified.get("contracts"))
            except (ValueError, TypeError, ArithmeticError, AttributeError) as exc:
                results.append({
                    "symbol": symbol, "side": side, "status": "SKIPPED",
                    "reason": "invalid_position_or_protection_quantity",
                    "error": type(exc).__name__,
                })
                continue
            if quantity != available or quantity != verified_quantity:
                results.append({"symbol": symbol, "side": side, "status": "SKIPPED", "reason": "position_quantity_changed"})
                continue
            proposed_stop = candidate.get("proposed_stop_loss")
            current_tp = verified.get("take_profit_price")
            if proposed_stop is None or current_tp is None:
                results.append({"symbol": symbol, "side": side, "status": "SKIPPED", "reason": "missing_stop_or_existing_tp_state"})
                continue
            try:
                filters = await contract_filters_reader(symbol)
                tick = _decimal(getattr(filters, "tick_size", None))
                rounding = ROUND_FLOOR if side == "LONG" else ROUND_CEILING
                rounded_stop = (_decimal(proposed_stop) / tick).to_integral_value(rounding=rounding) * tick
                if rounded_stop <= 0:
                    raise ValueError("invalid_exchange_tick")
                proposed_stop = format(rounded_stop, "f")
            except (ValueError, TypeError, ArithmeticError, AttributeError) as exc:
                results.append({
                    "symbol": symbol, "side": side, "status": "SKIPPED",
                    "reason": "invalid_stop_or_exchange_tick",
                    "error": type(exc).__name__,
                })
                continue
            async with submit_lock:
                # Read exact active orders again inside the global submission lock.
                try:
                    snapshot = await client.list_open_algo_orders(symbol=symbol)
                except Exception as exc:
                    results.append({
                        "symbol": symbol, "side": side, "status": "SKIPPED",
                        "reason": "exchange_order_snapshot_unavailable",
                        "error": type(exc).__name__,
                    })
                    continue
                rows = snapshot.get("data") if isinstance(snapshot, Mapping) else None
                if not isinstance(rows, list):
                    results.append({"symbol": symbol, "side": side, "status": "SKIPPED", "reason": "exchange_order_snapshot_invalid"})
                    continue
                close_side = "SELL" if side == "LONG" else "BUY"
                matching = [
                    row for row in rows
                    if isinstance(row, Mapping)
                    and str(row.get("symbol", "")).upper() == symbol
                    and str(row.get("positionSide", "")).upper() == side
                    and str(row.get("side", "")).upper() == close_side
                    and str(row.get("status", "")).upper() == "ORDER_NEW"
                ]
                stops = [row for row in matching if str(row.get("stopOrderType", "")).upper() == "STOP_LOSS"]
                targets = [row for row in matching if str(row.get("stopOrderType", "")).upper() == "TAKE_PROFIT"]
                if len(stops) != 1 or len(targets) != 1:
                    results.append({"symbol": symbol, "side": side, "status": "SKIPPED", "reason": "active_protection_not_unique"})
                    continue
                stop = stops[0]
                stop_trigger = str(stop.get("triggerBy") or "CONTRACT_PRICE").upper()
                tp_trigger = str(targets[0].get("triggerBy") or "CONTRACT_PRICE").upper()
                if (
                    _decimal(stop.get("stopPrice")) != _decimal(verified.get("stop_loss_price"))
                    or _decimal(targets[0].get("stopPrice")) != _decimal(current_tp)
                ):
                    results.append({"symbol": symbol, "side": side, "status": "SKIPPED", "reason": "protection_changed_since_audit"})
                    continue
                intent_key = f"{symbol}|{side}|{format(quantity, 'f')}"
                try:
                    result = await amend_and_verify_adaptive_stop(
                        client=client, symbol=symbol, position_side=side,
                        quantity=quantity, available_quantity=available,
                        mark_price=candidate.get("mark_price"),
                        current_stop_price=verified.get("stop_loss_price"),
                        proposed_stop_price=proposed_stop,
                        take_profit_price=current_tp,
                        trigger_by=stop_trigger,
                        take_profit_trigger_by=tp_trigger,
                        stop_order=stop, intent_key=intent_key,
                        begin_intent=begin_intent, finish_intent=finish_intent,
                    )
                    results.append(result)
                except AdaptiveProtectionError as exc:
                    results.append({"symbol": symbol, "side": side, "status": "SKIPPED", "reason": str(exc)[:120]})
    finally:
        close = getattr(client, "aclose", None)
        if callable(close):
            await close()

    return {
        "mode": "ADAPTIVE_PROFIT_PROTECTION",
        "candidates": sum(
            isinstance(item, Mapping) and item.get("action") == "UPDATE_PROTECTION"
            for item in audit.get("results", [])
        ),
        "verified": sum(item.get("status") == "VERIFIED" for item in results),
        "skipped": sum(item.get("status") == "SKIPPED" for item in results),
        "results": results,
        "skip_reasons": {
            reason: sum(
                item.get("reason") == reason
                for item in results if item.get("status") == "SKIPPED"
            )
            for reason in sorted({
                str(item.get("reason", "unknown"))
                for item in results if item.get("status") == "SKIPPED"
            })
        },
        "new_positions_opened": 0,
        "positions_closed": 0,
        "take_profit_amendments": 0,
    }
