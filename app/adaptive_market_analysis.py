"""Deterministic trend confirmation from validated, fully closed candles.

Trend strength is a normalized EMA spread in ATR units, not a probability.
The caller is responsible for freshness/continuity checks and for supplying
only exchange-validated closed candles.
"""
from __future__ import annotations

import math
from typing import Any


def _ema(values: list[float], period: int) -> float:
    if len(values) < period:
        raise ValueError("insufficient_candles_for_ema")
    alpha = 2.0 / (period + 1.0)
    result = sum(values[:period]) / period
    for value in values[period:]:
        result = alpha * value + (1.0 - alpha) * result
    return result


def derive_closed_candle_trend(candles: list[dict[str, Any]], atr: Any) -> dict[str, Any]:
    """Return LONG/SHORT/NEUTRAL, 0..1 EMA-spread score and last-two confirmations."""
    try:
        volatility = float(atr)
    except (TypeError, ValueError):
        raise ValueError("invalid_atr") from None
    if not math.isfinite(volatility) or volatility <= 0:
        raise ValueError("invalid_atr")
    if not isinstance(candles, list) or len(candles) < 30:
        raise ValueError("insufficient_closed_candles")

    closes: list[float] = []
    timestamps: list[int] = []
    for candle in candles:
        if not isinstance(candle, dict):
            raise ValueError("invalid_candle")
        try:
            close = float(candle["close"])
            stamp = int(candle["time"])
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ValueError("invalid_candle_fields") from None
        if not math.isfinite(close) or close <= 0:
            raise ValueError("invalid_candle_close")
        if isinstance(candle["time"], bool) or stamp != candle["time"]:
            raise ValueError("invalid_candle_timestamp")
        if timestamps and stamp <= timestamps[-1]:
            raise ValueError("candles_not_strictly_chronological")
        closes.append(close)
        timestamps.append(stamp)

    fast = _ema(closes[-60:], 9)
    slow = _ema(closes[-60:], 21)
    if fast > slow and closes[-1] > fast:
        trend = "LONG"
    elif fast < slow and closes[-1] < fast:
        trend = "SHORT"
    else:
        trend = "NEUTRAL"

    confirmations = 0
    if trend != "NEUTRAL":
        for end in (len(closes) - 1, len(closes) - 2):
            window = closes[:end + 1]
            if len(window) < 21:
                break
            local_fast = _ema(window[-60:], 9)
            local_slow = _ema(window[-60:], 21)
            agrees = (
                local_fast > local_slow and window[-1] > local_fast
                if trend == "LONG"
                else local_fast < local_slow and window[-1] < local_fast
            )
            if agrees:
                confirmations += 1
            else:
                break

    strength = min(1.0, abs(fast - slow) / volatility)
    return {
        "trend": trend,
        "trend_strength": round(strength, 6),
        "closed_candle_confirmations": confirmations,
        "strength_interpretation": "EMA9-EMA21 spread divided by ATR; score, not probability",
        "last_closed_candle_time": timestamps[-1],
        "candle_count": len(closes),
    }
