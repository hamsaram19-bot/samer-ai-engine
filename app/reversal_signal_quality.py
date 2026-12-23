"""Conservative, read-only multi-timeframe reversal signal quality assessment.

Inputs must be derived from closed candles and timestamped exchange observations.
This module does not fetch data, predict returns, or authorize exchange actions.
Thresholds are configurable reference heuristics, not calibrated probabilities.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping


class ReversalSignalInputError(ValueError):
    """Raised when a market observation is incomplete or malformed."""


def _d(value: Any, field: str, *, signed: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ReversalSignalInputError(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ReversalSignalInputError(f"invalid_{field}") from None
    if not result.is_finite() or (not signed and result < 0):
        raise ReversalSignalInputError(f"invalid_{field}")
    return result


def _fmt(value: Decimal) -> str:
    return format(value.normalize(), "f")


def assess_reversal_signal_quality(
    *,
    timeframes: Mapping[str, Mapping[str, Any]],
    spread_pct: Any,
    funding_rate_pct: Any,
    max_spread_pct: Any = "0.15",
    max_abs_funding_rate_pct: Any = "0.10",
    min_adx: Any = "20",
    min_volume_ratio: Any = "1.0",
    min_confidence: Any = "0.75",
) -> dict[str, Any]:
    """Assess 5m/15m/1h closed-candle agreement; advisory only.

    Each timeframe must contain fast_ema, slow_ema, adx, volume_ratio,
    closed_closes (at least three closes, newest last), and age_seconds.
    The two latest closed candles must move in the proposed direction.
    The 15m and 1h trends must agree; 5m must agree as well. Confidence is a
    transparent heuristic score, never a win probability.
    """
    required = ("5m", "15m", "1h")
    if not isinstance(timeframes, Mapping) or set(timeframes) != set(required):
        raise ReversalSignalInputError("exact_5m_15m_1h_timeframes_required")

    spread = _d(spread_pct, "spread_pct")
    funding = _d(funding_rate_pct, "funding_rate_pct", signed=True)
    spread_limit = _d(max_spread_pct, "max_spread_pct")
    funding_limit = _d(max_abs_funding_rate_pct, "max_abs_funding_rate_pct")
    adx_floor = _d(min_adx, "min_adx")
    volume_floor = _d(min_volume_ratio, "min_volume_ratio")
    confidence_floor = _d(min_confidence, "min_confidence")
    if spread_limit <= 0 or funding_limit <= 0 or adx_floor > 100 or volume_floor <= 0 or confidence_floor > 1:
        raise ReversalSignalInputError("invalid_reversal_threshold")

    observations: dict[str, dict[str, Any]] = {}
    scores: dict[str, Decimal] = {}
    directions: dict[str, str] = {}
    freshness_limits = {"5m": Decimal("45"), "15m": Decimal("120"), "1h": Decimal("300")}

    for tf in required:
        row = timeframes[tf]
        if not isinstance(row, Mapping):
            raise ReversalSignalInputError(f"invalid_{tf}_snapshot")
        fast = _d(row.get("fast_ema"), f"{tf}_fast_ema")
        slow = _d(row.get("slow_ema"), f"{tf}_slow_ema")
        adx = _d(row.get("adx"), f"{tf}_adx")
        volume = _d(row.get("volume_ratio"), f"{tf}_volume_ratio")
        age = _d(row.get("age_seconds"), f"{tf}_age_seconds")
        closes = row.get("closed_closes")
        if not isinstance(closes, (list, tuple)) or len(closes) < 3:
            raise ReversalSignalInputError(f"{tf}_requires_three_closed_candles")
        prices = [_d(v, f"{tf}_closed_close") for v in closes[-3:]]
        if any(p <= 0 for p in prices):
            raise ReversalSignalInputError(f"invalid_{tf}_closed_close")
        if age > freshness_limits[tf]:
            return {
                "status": "BLOCKED", "reason": f"{tf}_market_data_stale",
                "direction": "NEUTRAL", "confidence": "0",
                "timeframe_directions": directions,
                "execution_authorized": False, "advisory_only": True,
            }
        ema_direction = "LONG" if fast > slow else "SHORT" if fast < slow else "NEUTRAL"
        candle_direction = (
            "LONG" if prices[-1] > prices[-2] > prices[-3]
            else "SHORT" if prices[-1] < prices[-2] < prices[-3]
            else "NEUTRAL"
        )
        direction = ema_direction if ema_direction == candle_direction else "NEUTRAL"
        adx_quality = min(Decimal("1"), adx / Decimal("40"))
        volume_quality = min(Decimal("1"), volume / Decimal("1.5"))
        score = (
            Decimal("0.40") * (Decimal("1") if direction != "NEUTRAL" else Decimal("0"))
            + Decimal("0.35") * adx_quality
            + Decimal("0.25") * volume_quality
        )
        if adx < adx_floor or volume < volume_floor:
            direction = "NEUTRAL"
        directions[tf] = direction
        scores[tf] = score
        observations[tf] = {
            "direction": direction,
            "score": score,
            "adx": adx,
            "volume_ratio": volume,
            "age_seconds": age,
        }

    if spread > spread_limit:
        reason = "spread_too_wide"
    elif abs(funding) > funding_limit:
        reason = "funding_extreme"
    elif len(set(directions.values())) != 1 or "NEUTRAL" in directions.values():
        reason = "timeframe_trend_disagreement"
    else:
        reason = "multi_timeframe_confirmation"
    direction = directions["1h"] if reason == "multi_timeframe_confirmation" else "NEUTRAL"
    confidence = min(scores.values()) if direction != "NEUTRAL" else Decimal("0")
    if direction != "NEUTRAL" and confidence < confidence_floor:
        direction = "NEUTRAL"
        reason = "confidence_below_threshold"
        confidence = Decimal("0")

    return {
        "status": "CONFIRMED" if direction != "NEUTRAL" else "BLOCKED",
        "reason": reason,
        "direction": direction,
        "confidence": _fmt(confidence),
        "confidence_is_win_probability": False,
        "timeframe_directions": directions,
        "timeframe_scores": {tf: _fmt(scores[tf]) for tf in required},
        "spread_pct": _fmt(spread),
        "funding_rate_pct": _fmt(funding),
        "execution_authorized": False,
        "advisory_only": True,
        "requires_separate_position_and_margin_preflight": True,
    }
