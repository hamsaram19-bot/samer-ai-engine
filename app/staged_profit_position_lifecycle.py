"""Resolve a live Toobit position to one durable SAMER entry lifecycle.

This is a pure, fail-closed projection helper. It does not read the exchange,
persist state, calculate PnL, or submit/cancel/amend orders.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping


class StagedPositionLifecycleError(ValueError):
    """The live position cannot be mapped to one unambiguous bot lifecycle."""


def _decimal(value: Any, field: str, *, allow_zero: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise StagedPositionLifecycleError(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise StagedPositionLifecycleError(f"invalid_{field}") from None
    if not result.is_finite() or result < 0 or (not allow_zero and result == 0):
        raise StagedPositionLifecycleError(f"invalid_{field}")
    return result


def _required_text(row: Mapping[str, Any], key: str) -> str:
    value = str(row.get(key) or "").strip()
    if not value:
        raise StagedPositionLifecycleError(f"missing_{key}")
    return value


def _project_candidate(
    entry: Mapping[str, Any],
    stage_intents: Iterable[Mapping[str, Any]],
    *,
    symbol: str,
    position_side: str,
) -> dict[str, Any] | None:
    if str(entry.get("symbol") or "").strip().upper() != symbol:
        return None
    if str(entry.get("position_side") or "").strip().upper() != position_side:
        return None
    state = str(entry.get("state") or "").strip().upper()
    if state in {"REJECTED", "CANCELLED", "EXPIRED"}:
        # A terminal order with no executed quantity cannot own the current
        # position. If it claims a fill, its lifecycle needs explicit review.
        executed_raw = entry.get("executed_quantity", "0")
        executed_value = _decimal(
            executed_raw, "entry_executed_quantity", allow_zero=True
        )
        if executed_value == 0:
            return None
        raise StagedPositionLifecycleError("terminal_entry_has_unexpected_fill")
    if state not in {"FILLED", "PARTIALLY_FILLED", "CANCELED"}:
        raise StagedPositionLifecycleError("entry_order_state_not_reconciled")
    if state == "CANCELED":
        canceled_fill = _decimal(
            entry.get("executed_quantity"), "entry_executed_quantity",
            allow_zero=True,
        )
        if canceled_fill == 0:
            return None

    # Local entry identity and quantity equality alone cannot prove that
    # a historical entry is still the currently open exchange position after
    # manual close/reopen or an out-of-band account action. A separate
    # authoritative reconciliation step must set this proof flag.
    if entry.get("lifecycle_verified") is not True:
        raise StagedPositionLifecycleError("entry_lifecycle_not_authoritatively_verified")

    client_id = _required_text(entry, "client_order_id")
    exchange_id = _required_text(entry, "exchange_order_id")
    entry_qty = _decimal(entry.get("executed_quantity"), "entry_executed_quantity")
    key = f"toobit-entry:{client_id}:{exchange_id}"

    protection = entry.get("protection")
    if not isinstance(protection, Mapping):
        raise StagedPositionLifecycleError("entry_protection_metadata_missing")
    for field in (
        "stop_loss_order_id", "stop_loss_client_order_id",
        "take_profit_order_id", "take_profit_client_order_id",
        "stop_price", "take_profit_price",
    ):
        _required_text(protection, field)

    close_qty = Decimal("0")
    for intent in stage_intents:
        if not isinstance(intent, Mapping) or str(intent.get("position_key") or "") != key:
            continue
        state = str(intent.get("state") or "").strip().upper()
        if state != "VERIFIED":
            raise StagedPositionLifecycleError("staged_close_outcome_not_fully_verified")
        requested = _decimal(intent.get("requested_quantity"), "stage_requested_quantity")
        executed = _decimal(
            intent.get("executed_quantity"), "stage_executed_quantity", allow_zero=True
        )
        if executed != requested:
            raise StagedPositionLifecycleError("verified_stage_quantity_mismatch")
        close_qty += executed

    remaining = entry_qty - close_qty
    if remaining <= 0:
        return None

    protected_qty = _decimal(
        protection.get("protected_quantity"), "protected_quantity"
    )
    if protected_qty != remaining:
        raise StagedPositionLifecycleError("remaining_position_protection_quantity_mismatch")

    return {
        "position_key": key,
        "client_order_id": client_id,
        "exchange_order_id": exchange_id,
        "symbol": symbol,
        "position_side": position_side,
        "entry_executed_quantity": str(entry_qty),
        "verified_staged_close_quantity": str(close_qty),
        "expected_remaining_quantity": str(remaining),
        "protection_verified_quantity": str(protected_qty),
    }


def resolve_staged_position_lifecycle(
    *,
    symbol: str,
    position_side: str,
    exchange_contracts: Any,
    entry_orders: Iterable[Mapping[str, Any]],
    stage_intents: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Resolve exactly one current exchange position to a protected bot entry.

    Multiple historical entries are allowed as input, but only one may project
    to the exact current exchange quantity. Ambiguous or unsafe stage state,
    missing protection identity, quantity drift, and untracked positions fail
    closed. All quantities are exchange contract units.
    """
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_side = str(position_side or "").strip().upper()
    if not normalized_symbol or normalized_side not in {"LONG", "SHORT"}:
        raise StagedPositionLifecycleError("invalid_position_identity")
    current = _decimal(exchange_contracts, "exchange_contracts")

    entries = list(entry_orders)
    intents = list(stage_intents)
    candidates: list[dict[str, Any]] = []
    errors: list[str] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise StagedPositionLifecycleError("invalid_entry_order_record")
        if (
            str(entry.get("symbol") or "").strip().upper() != normalized_symbol
            or str(entry.get("position_side") or "").strip().upper() != normalized_side
        ):
            continue
        try:
            candidate = _project_candidate(
                entry, intents, symbol=normalized_symbol,
                position_side=normalized_side,
            )
        except StagedPositionLifecycleError as exc:
            errors.append(str(exc))
            continue
        if candidate is not None and Decimal(candidate["expected_remaining_quantity"]) == current:
            candidates.append(candidate)

    # Any unresolvable historical entry on this symbol/side makes the
    # exchange position attribution ambiguous; do not silently ignore it just
    # because another entry happens to have the same current quantity.
    if errors:
        raise StagedPositionLifecycleError(errors[0])
    if len(candidates) != 1:
        if len(candidates) > 1:
            raise StagedPositionLifecycleError("entry_lifecycle_match_ambiguous")
        raise StagedPositionLifecycleError("exchange_position_has_no_exact_bot_lifecycle_match")
    return candidates[0]
