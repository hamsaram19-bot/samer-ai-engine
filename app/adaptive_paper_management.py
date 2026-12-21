"""Paper-only adaptive management for an already-open simulated position.

This module is deliberately pure: it consumes a paper position and validated
closed candles and returns a decision. It has no exchange client, HTTP, or
order-submission dependency.
"""
from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from app.adaptive_market_analysis import (
    calculate_atr_from_closed_candles,
    derive_closed_candle_trend,
    validate_closed_candle_sequence,
)
from app.adaptive_position_management import build_adaptive_position_decision

PAPER_INTERVAL_MS = 15 * 60 * 1000


def _positive(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("invalid_position_value") from None
    if not number.is_finite() or number <= 0:
        raise ValueError("invalid_position_value")
    return number


def manage_paper_position(
    position: Mapping[str, Any],
    *,
    mark_price: Any,
    candles: list[dict[str, Any]],
    now_ms: int,
    interval_ms: int = PAPER_INTERVAL_MS,
) -> dict[str, Any]:
    """Evaluate one Paper position; malformed or stale inputs always HOLD."""
    base = {
        "mode": "PAPER_ONLY_ADAPTIVE_MANAGEMENT",
        "action": "HOLD",
        "reason": "invalid_or_unverified_inputs",
        "allow_reverse_entry": False,
        "exchange_mutations": 0,
    }
    if not isinstance(position, Mapping):
        return base
    try:
        side = str(position.get("side", "")).strip().upper()
        if side not in {"LONG", "SHORT"}:
            raise ValueError("invalid_side")
        entry = _positive(position.get("entry_price"))
        mark = _positive(mark_price)
        stop = _positive(position.get("stop_loss"))
        target = _positive(position.get("take_profit"))
        quantity = _positive(position.get("quantity"))
        if not isinstance(now_ms, int) or isinstance(now_ms, bool) or now_ms < 0:
            raise ValueError("invalid_clock")
        validate_closed_candle_sequence(
            candles, interval_ms=interval_ms, now_ms=now_ms
        )
        atr = calculate_atr_from_closed_candles(candles, period=14)
        trend = derive_closed_candle_trend(candles, atr)
        decision = build_adaptive_position_decision(
            side=side,
            entry_price=entry,
            mark_price=mark,
            atr=atr,
            current_stop_loss=stop,
            current_take_profit=target,
            confirmed_trend=trend["trend"],
            closed_candle_confirmations=trend["closed_candle_confirmations"],
            trend_strength=trend["trend_strength"],
            market_data_fresh=True,
        )
        return {
            **base,
            "action": decision["action"],
            "reason": decision["reason"],
            "symbol": str(position.get("symbol", "")),
            "side": side,
            "trend": trend["trend"],
            "trend_strength": trend["trend_strength"],
            "closed_candle_confirmations": trend["closed_candle_confirmations"],
            "atr": str(atr),
            "mark_price": str(mark),
            "quantity": str(quantity),
            "stop_loss": decision.get("stop_loss"),
            "take_profit": decision.get("take_profit"),
            "allow_reverse_entry": False,
            "reverse_entry_requires_confirmed_close": True,
            "exchange_mutations": 0,
        }
    except (ValueError, TypeError, ArithmeticError, KeyError):
        return base
