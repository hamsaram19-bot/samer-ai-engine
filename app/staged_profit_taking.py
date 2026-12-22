"""Deterministic staged profit-taking planner; no exchange I/O or order authority.

All profit thresholds use net PnL after fees, funding and slippage supplied by
the caller. The executor must persist each stage intent and reconcile fills
before marking a stage complete.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any, Iterable


STAGED_PROFIT_LEVELS: tuple[tuple[str, Decimal, Decimal], ...] = (
    ("P1", Decimal("1.0"), Decimal("0.25")),
    ("P2", Decimal("1.5"), Decimal("0.25")),
    ("P3", Decimal("2.0"), Decimal("0.25")),
)


def _positive(value: Any, field: str, *, allow_zero: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"invalid_{field}") from None
    if not result.is_finite() or result < 0 or (not allow_zero and result == 0):
        raise ValueError(f"invalid_{field}")
    return result


def _completed(value: Iterable[str]) -> set[str]:
    if isinstance(value, (str, bytes)):
        raise ValueError("invalid_completed_profit_stages")
    result = set(value)
    known = {stage for stage, _, _ in STAGED_PROFIT_LEVELS}
    if not result.issubset(known):
        raise ValueError("unknown_completed_profit_stage")
    return result


def plan_staged_profit_take(
    *,
    side: str,
    initial_quantity: Any,
    remaining_quantity: Any,
    net_profit_after_costs: Any,
    initial_risk_amount: Any,
    quantity_step: Any,
    minimum_quantity: Any,
    completed_stages: Iterable[str] = (),
) -> dict[str, Any]:
    """Plan at most the next eligible partial close, measured in net R.

    Default schedule: close 25% of original size at +1R, +1.5R and +2R,
    leaving approximately 25% as a runner. Quantities are floored to the
    exchange step. A stage is skipped (not marked complete) if it cannot meet
    the minimum order size or would leave a non-zero dust remainder.
    """
    direction = str(side).strip().upper()
    if direction not in {"LONG", "SHORT"}:
        raise ValueError("invalid_position_side")
    initial = _positive(initial_quantity, "initial_quantity")
    remaining = _positive(remaining_quantity, "remaining_quantity")
    if remaining > initial:
        raise ValueError("remaining_quantity_exceeds_initial")
    try:
        net_profit = Decimal(str(net_profit_after_costs))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("invalid_net_profit_after_costs") from None
    if not net_profit.is_finite():
        raise ValueError("invalid_net_profit_after_costs")
    risk = _positive(initial_risk_amount, "initial_risk_amount")
    step = _positive(quantity_step, "quantity_step")
    minimum = _positive(minimum_quantity, "minimum_quantity")
    completed = _completed(completed_stages)
    net_r = net_profit / risk
    if net_profit <= 0:
        return {
            "action": "HOLD",
            "reason": "net_profit_not_positive_after_costs",
            "net_r": format(net_r, "f"),
        }

    for stage, threshold_r, fraction in STAGED_PROFIT_LEVELS:
        if stage in completed or net_r < threshold_r:
            continue
        raw_close = initial * fraction
        close_qty = (raw_close / step).to_integral_value(rounding=ROUND_DOWN) * step
        if close_qty < minimum:
            return {
                "action": "HOLD",
                "reason": "stage_quantity_below_exchange_minimum",
                "stage": stage,
                "net_r": format(net_r, "f"),
            }
        if close_qty > remaining:
            return {
                "action": "HOLD",
                "reason": "stage_quantity_exceeds_live_remainder",
                "stage": stage,
                "net_r": format(net_r, "f"),
            }
        remainder = remaining - close_qty
        if remainder != 0 and remainder < minimum:
            return {
                "action": "HOLD",
                "reason": "stage_would_leave_untradeable_dust",
                "stage": stage,
                "net_r": format(net_r, "f"),
            }
        return {
            "action": "PARTIAL_CLOSE",
            "stage": stage,
            "threshold_net_r": format(threshold_r, "f"),
            "net_r": format(net_r, "f"),
            "close_quantity": format(close_qty, "f"),
            "expected_remaining_quantity": format(remainder, "f"),
            "close_side": "SELL" if direction == "LONG" else "BUY",
            "position_side": direction,
            "reduce_only_semantics_required": True,
            "must_reconcile_exchange_fill_before_next_stage": True,
        }
    return {
        "action": "HOLD",
        "reason": "no_new_net_profit_stage_reached",
        "net_r": format(net_r, "f"),
    }
