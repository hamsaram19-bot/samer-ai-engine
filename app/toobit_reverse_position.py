"""Fail-closed planner for Toobit USDT-M reverse-position operations.

This module only validates whether a reverse operation could be prepared. It
never signs requests, cancels orders, closes positions, or opens new positions.
The exchange account mode and the replacement protection plan must be verified
by independent, fresh exchange reads before an executor may be considered.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
from typing import Any


class ReversePositionPlanError(ValueError):
    """Raised when the supplied reverse-position snapshot is malformed."""


def _decimal(value: Any, field: str, *, allow_zero: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ReversePositionPlanError(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ReversePositionPlanError(f"invalid_{field}") from None
    if not result.is_finite() or result < 0 or (not allow_zero and result == 0):
        raise ReversePositionPlanError(f"invalid_{field}")
    return result


def build_toobit_reverse_position_plan(
    *,
    symbol: str,
    position_side: str,
    contracts: Any,
    available_contracts: Any,
    account_position_mode: str,
    confirmed_trend: str,
    closed_candle_confirmations: int,
    trend_strength: Any,
    market_data_fresh: bool,
    position_snapshot_fresh: bool,
    protection_verified: bool,
    open_orders_count: int,
    staged_profit_state: str,
    margin_preflight_passed: bool,
    replacement_protection_plan_verified: bool,
    endpoint_supported_for_account_mode: bool,
) -> dict[str, Any]:
    """Return a blocked result or a non-executable reverse plan.

    A READY result is deliberately not an execution authorization. It is
    emitted only for an exact, fully available position in verified ONE_WAY
    mode, with a confirmed opposite trend, no pending orders/staged lifecycle,
    verified margin, and a complete replacement TP/SL plan.
    """
    normalized_symbol = str(symbol or "").strip().upper()
    side = str(position_side or "").strip().upper()
    mode = str(account_position_mode or "").strip().upper()
    trend = str(confirmed_trend or "").strip().upper()
    stage = str(staged_profit_state or "").strip().upper()

    if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized_symbol):
        raise ReversePositionPlanError("invalid_futures_symbol")
    if side not in {"LONG", "SHORT"}:
        raise ReversePositionPlanError("invalid_position_side")
    if trend not in {"LONG", "SHORT", "NEUTRAL"}:
        raise ReversePositionPlanError("invalid_confirmed_trend")
    if mode not in {"ONE_WAY", "HEDGE", "UNKNOWN"}:
        raise ReversePositionPlanError("invalid_account_position_mode")
    if not isinstance(closed_candle_confirmations, int) or isinstance(closed_candle_confirmations, bool) or closed_candle_confirmations < 0:
        raise ReversePositionPlanError("invalid_closed_candle_confirmations")
    if not isinstance(open_orders_count, int) or isinstance(open_orders_count, bool) or open_orders_count < 0:
        raise ReversePositionPlanError("invalid_open_orders_count")

    qty = _decimal(contracts, "contracts")
    available = _decimal(available_contracts, "available_contracts")
    strength = _decimal(trend_strength, "trend_strength", allow_zero=True)
    if strength > 1:
        raise ReversePositionPlanError("invalid_trend_strength")

    opposite = trend == ("SHORT" if side == "LONG" else "LONG")
    checks = [
        (mode == "ONE_WAY", "toobit_reverse_endpoint_requires_verified_one_way_mode"),
        (endpoint_supported_for_account_mode is True, "reverse_endpoint_not_verified_for_account_mode"),
        (market_data_fresh is True, "market_data_not_fresh"),
        (position_snapshot_fresh is True, "position_snapshot_not_fresh"),
        (qty == available, "position_not_fully_available"),
        (protection_verified is True, "existing_protection_not_verified"),
        (open_orders_count == 0, "pending_orders_must_be_reconciled"),
        (stage in {"NONE", "INACTIVE"}, "staged_profit_lifecycle_not_clear"),
        (margin_preflight_passed is True, "reverse_margin_preflight_not_passed"),
        (replacement_protection_plan_verified is True, "replacement_tp_sl_plan_not_verified"),
        (opposite and closed_candle_confirmations >= 2 and strength >= Decimal("0.70"),
         "opposite_trend_not_confirmed"),
    ]
    for passed, reason in checks:
        if not passed:
            return {
                "status": "BLOCKED",
                "symbol": normalized_symbol,
                "position_side": side,
                "reason": reason,
                "exchange_mutation_performed": False,
                "execution_authorized": False,
            }

    return {
        "status": "READY_FOR_SEPARATE_EXECUTION_APPROVAL",
        "symbol": normalized_symbol,
        "position_side": side,
        "reverse_side": "SHORT" if side == "LONG" else "LONG",
        "quantity_contracts": format(qty.normalize(), "f"),
        "confirmed_trend": trend,
        "closed_candle_confirmations": closed_candle_confirmations,
        "trend_strength": format(strength.normalize(), "f"),
        "exchange_mutation_performed": False,
        "execution_authorized": False,
        "requires_exchange_fill_and_position_readback": True,
        "requires_new_position_tp_sl_readback": True,
    }
