"""Net-of-cost position exit planning for linear USDT-M futures.

Pure decision logic: no exchange I/O and no order placement. All fees,
funding and other costs are explicit; missing cost inputs fail closed.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any


def _d(value: Any, name: str, *, allow_negative: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"invalid_{name}") from None
    if not result.is_finite() or (not allow_negative and result < 0):
        raise ValueError(f"invalid_{name}")
    return result


def _price(value: Any, name: str) -> Decimal:
    result = _d(value, name)
    if result <= 0:
        raise ValueError(f"invalid_{name}")
    return result


def _fmt(value: Decimal) -> str:
    return format(value, "f")


def evaluate_net_exit_plan(
    *,
    side: str,
    entry_price: Any,
    mark_price: Any,
    remaining_quantity: Any,
    entry_fee_rate: Any,
    exit_fee_rate: Any,
    accrued_funding_usdt: Any = 0,
    projected_funding_usdt: Any = 0,
    extra_costs_usdt: Any = 0,
    exit_slippage_rate: Any = 0,
    continuation_score: Any = 0,
    reversal_score: Any = 0,
    minimum_net_profit_usdt: Any = 0,
    partial_fraction: Any = "0.5",
) -> dict[str, Any]:
    """Choose staged profit-taking or an aggressive hold using net economics.

    continuation_score and reversal_score are normalized [0,1] inputs from
    the caller's validated signal model. Funding values are signed costs:
    positive means paid, negative means received. Entry fee is already paid
    and is included in lifetime net PnL, not charged again on exit.
    """
    direction = str(side).strip().upper()
    if direction not in {"LONG", "SHORT"}:
        raise ValueError("invalid_side")
    entry = _price(entry_price, "entry_price")
    mark = _price(mark_price, "mark_price")
    qty = _price(remaining_quantity, "remaining_quantity")
    entry_rate = _d(entry_fee_rate, "entry_fee_rate")
    exit_rate = _d(exit_fee_rate, "exit_fee_rate")
    slip = _d(exit_slippage_rate, "exit_slippage_rate")
    accrued = _d(accrued_funding_usdt, "accrued_funding_usdt", allow_negative=True)
    projected = _d(projected_funding_usdt, "projected_funding_usdt", allow_negative=True)
    extras = _d(extra_costs_usdt, "extra_costs_usdt")
    minimum = _d(minimum_net_profit_usdt, "minimum_net_profit_usdt")
    continuation = _d(continuation_score, "continuation_score")
    reversal = _d(reversal_score, "reversal_score")
    fraction = _d(partial_fraction, "partial_fraction")
    if any(x >= 1 for x in (entry_rate, exit_rate, slip)):
        raise ValueError("fee_and_slippage_rates_must_be_below_one")
    if continuation > 1 or reversal > 1 or fraction <= 0 or fraction >= 1:
        raise ValueError("invalid_signal_score_or_partial_fraction")

    sign = Decimal(1) if direction == "LONG" else Decimal(-1)
    effective_exit = mark * (Decimal(1) - slip * sign)
    if effective_exit <= 0:
        raise ValueError("invalid_effective_exit_price")
    entry_notional = entry * qty
    mark_notional = effective_exit * qty
    entry_fee = entry_notional * entry_rate
    estimated_exit_fee = mark_notional * exit_rate
    gross_unrealized = (effective_exit - entry) * qty * sign
    total_costs = entry_fee + estimated_exit_fee + accrued + projected + extras
    net_if_full_exit = gross_unrealized - total_costs

    # A staged exit has two fills; estimate the first and residual leg
    # independently so minimum profit is tested after both fee charges.
    first_qty = qty * fraction
    residual_qty = qty - first_qty
    first_notional = effective_exit * first_qty
    residual_notional = effective_exit * residual_qty
    first_exit_fee = first_notional * exit_rate
    residual_exit_fee = residual_notional * exit_rate
    staged_net = gross_unrealized - entry_fee - first_exit_fee - residual_exit_fee - accrued - projected - extras

    # Preserve upside only when continuation materially dominates reversal
    # and full exit remains above the owner's net-profit floor.
    aggressive = (
        continuation >= Decimal("0.70")
        and continuation - reversal >= Decimal("0.20")
        and net_if_full_exit >= minimum
    )
    mode = "AGGRESSIVE_TRAILING_HOLD" if aggressive else "STAGED_PROFIT_TAKE"
    return {
        "mode": mode,
        "side": direction,
        "quantity": _fmt(qty),
        "effective_exit_price": _fmt(effective_exit),
        "gross_unrealized_pnl_usdt": _fmt(gross_unrealized),
        "entry_fee_usdt": _fmt(entry_fee),
        "estimated_exit_fee_usdt": _fmt(estimated_exit_fee),
        "accrued_funding_usdt": _fmt(accrued),
        "projected_funding_usdt": _fmt(projected),
        "extra_costs_usdt": _fmt(extras),
        "total_estimated_costs_usdt": _fmt(total_costs),
        "net_if_full_exit_usdt": _fmt(net_if_full_exit),
        "staged_net_if_all_remaining_quantity_exits_usdt": _fmt(staged_net),
        "minimum_net_profit_usdt": _fmt(minimum),
        "first_exit_quantity": _fmt(first_qty),
        "residual_quantity": _fmt(residual_qty),
        "first_exit_fee_usdt": _fmt(first_exit_fee),
        "residual_exit_fee_usdt": _fmt(residual_exit_fee),
        "continuation_score": _fmt(continuation),
        "reversal_score": _fmt(reversal),
        "profit_floor_met": net_if_full_exit >= minimum,
        "must_recalculate_on_each_fill_or_funding_event": True,
        "must_verify_exchange_fill_and_protection_readback": True,
    }
