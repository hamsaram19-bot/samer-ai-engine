"""Pure, fail-closed policy for adaptive management of an existing futures position.

This module deliberately performs no exchange I/O. Callers must supply fresh,
validated market inputs and must verify every proposed protection change by
reading the effective orders back from the exchange.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any


def _positive(value: Any, name: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"invalid_{name}") from None
    if not result.is_finite() or result <= 0:
        raise ValueError(f"invalid_{name}")
    return result


def _optional_positive(value: Any, name: str) -> Decimal | None:
    if value is None:
        return None
    return _positive(value, name)


def _fmt(value: Decimal) -> str:
    return format(value.normalize(), "f")


def build_adaptive_position_decision(
    *,
    side: str,
    entry_price: Any,
    mark_price: Any,
    atr: Any,
    current_stop_loss: Any = None,
    current_take_profit: Any = None,
    confirmed_trend: str = "NEUTRAL",
    closed_candle_confirmations: int = 0,
    trend_strength: Any = 0,
    market_data_fresh: bool = False,
) -> dict[str, Any]:
    """Return HOLD, UPDATE_PROTECTION, or CLOSE_AND_REEVALUATE.

    Opposite-trend exits require >=2 closed-candle confirmations and strength
    >=0.70. Stops are monotonic: they may tighten, never move farther from
    the market. Break-even protection starts at +1 ATR; trailing starts at
    +1.5 ATR. A same-direction strong trend may extend TP, never reduce it.
    """
    direction = str(side).strip().upper()
    if direction not in {"LONG", "SHORT"}:
        raise ValueError("invalid_position_side")
    entry = _positive(entry_price, "entry_price")
    mark = _positive(mark_price, "mark_price")
    volatility = _positive(atr, "atr")
    stop = _optional_positive(current_stop_loss, "current_stop_loss")
    target = _optional_positive(current_take_profit, "current_take_profit")
    trend = str(confirmed_trend).strip().upper()
    if trend not in {"LONG", "SHORT", "NEUTRAL"}:
        raise ValueError("invalid_confirmed_trend")
    try:
        strength = Decimal(str(trend_strength))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("invalid_trend_strength") from None
    if not strength.is_finite() or strength < 0 or strength > 1:
        raise ValueError("invalid_trend_strength")
    if not isinstance(closed_candle_confirmations, int) or isinstance(closed_candle_confirmations, bool) or closed_candle_confirmations < 0:
        raise ValueError("invalid_closed_candle_confirmations")

    base = {
        "side": direction,
        "trend": trend,
        "confirmations": closed_candle_confirmations,
        "reason": "market_data_stale_or_unverified",
        "stop_loss": _fmt(stop) if stop is not None else None,
        "take_profit": _fmt(target) if target is not None else None,
    }
    if not market_data_fresh:
        return {"action": "HOLD", **base}

    opposite = trend == ("SHORT" if direction == "LONG" else "LONG")
    if opposite and closed_candle_confirmations >= 2 and strength >= Decimal("0.70"):
        return {
            "action": "CLOSE_AND_REEVALUATE",
            **{**base, "reason": "confirmed_opposite_trend"},
            "allow_reverse_entry": False,
        }

    # If an existing protection leg is already on the wrong side of the
    # current mark, its exchange state may be triggered, stale, or ambiguous.
    # Do not amend either leg until a separate reconciliation confirms state.
    invalid_stop_geometry = stop is not None and (
        (direction == "LONG" and stop >= mark)
        or (direction == "SHORT" and stop <= mark)
    )
    invalid_target_geometry = target is not None and (
        (direction == "LONG" and target <= mark)
        or (direction == "SHORT" and target >= mark)
    )
    if invalid_stop_geometry or invalid_target_geometry:
        return {
            "action": "HOLD",
            **{**base, "reason": "existing_protection_not_bracketing_live_mark"},
        }

    signed_move = mark - entry if direction == "LONG" else entry - mark
    candidate_stop = stop
    if signed_move >= volatility:
        breakeven = entry
        candidate_stop = breakeven if candidate_stop is None else (
            max(candidate_stop, breakeven) if direction == "LONG"
            else min(candidate_stop, breakeven)
        )
    if signed_move >= volatility * Decimal("1.5"):
        trailing = mark - volatility * Decimal("1.5") if direction == "LONG" else mark + volatility * Decimal("1.5")
        candidate_stop = trailing if candidate_stop is None else (
            max(candidate_stop, trailing) if direction == "LONG"
            else min(candidate_stop, trailing)
        )

    candidate_target = target
    if trend == direction and closed_candle_confirmations >= 2 and strength >= Decimal("0.70"):
        extended = mark + volatility * Decimal("2") if direction == "LONG" else mark - volatility * Decimal("2")
        if extended > 0:
            candidate_target = extended if candidate_target is None else (
                max(candidate_target, extended) if direction == "LONG"
                else min(candidate_target, extended)
            )

    changed = candidate_stop != stop or candidate_target != target
    if not changed:
        return {"action": "HOLD", **{**base, "reason": "no_safe_protection_improvement"}}
    return {
        "action": "UPDATE_PROTECTION",
        **{**base, "reason": "atr_trailing_or_confirmed_trend_extension"},
        "stop_loss": _fmt(candidate_stop) if candidate_stop is not None else None,
        "take_profit": _fmt(candidate_target) if candidate_target is not None else None,
        "must_verify_exchange_readback": True,
        "preserve_existing_leg_until_replacement_verified": True,
    }
