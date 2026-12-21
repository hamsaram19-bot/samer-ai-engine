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


def calculate_atr_from_closed_candles(
    candles: list[dict[str, Any]], period: int = 14
) -> float:
    """Calculate a simple-mean ATR from fully closed OHLC candles.

    Requires period+1 candles so each true range has a previous close.
    Candle freshness/continuity must be validated by the caller first.
    """
    if not isinstance(period, int) or isinstance(period, bool) or period < 1:
        raise ValueError("invalid_atr_period")
    if not isinstance(candles, list) or len(candles) < period + 1:
        raise ValueError("insufficient_candles_for_atr")
    true_ranges: list[float] = []
    previous_close = None
    for candle in candles:
        if not isinstance(candle, dict):
            raise ValueError("invalid_candle")
        try:
            high = float(candle["high"])
            low = float(candle["low"])
            close = float(candle["close"])
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ValueError("invalid_atr_ohlc") from None
        if (
            not all(math.isfinite(value) and value > 0 for value in (high, low, close))
            or high < low or close < low or close > high
        ):
            raise ValueError("invalid_atr_ohlc")
        if previous_close is not None:
            true_range = max(high - low, abs(high - previous_close), abs(low - previous_close))
            if not math.isfinite(true_range) or true_range <= 0:
                raise ValueError("invalid_true_range")
            true_ranges.append(true_range)
        previous_close = close
    value = sum(true_ranges[-period:]) / period
    if not math.isfinite(value) or value <= 0:
        raise ValueError("invalid_calculated_atr")
    return value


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

def validate_closed_candle_sequence(
    candles: list[dict[str, Any]],
    *,
    interval_ms: int,
    now_ms: int,
    max_age_intervals: int = 2,
) -> dict[str, Any]:
    """Fail closed unless candles are aligned, contiguous, closed and fresh."""
    if (not isinstance(interval_ms, int) or isinstance(interval_ms, bool) or interval_ms <= 0
            or not isinstance(now_ms, int) or isinstance(now_ms, bool) or now_ms < 0
            or not isinstance(max_age_intervals, int) or isinstance(max_age_intervals, bool)
            or max_age_intervals < 1):
        raise ValueError("invalid_candle_validation_parameters")
    if not isinstance(candles, list) or not candles:
        raise ValueError("missing_closed_candles")
    stamps = []
    for candle in candles:
        if not isinstance(candle, dict):
            raise ValueError("invalid_candle")
        stamp = candle.get("time")
        if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp < 0:
            raise ValueError("invalid_candle_timestamp")
        stamps.append(stamp)
    if any(right <= left for left, right in zip(stamps, stamps[1:])):
        raise ValueError("candles_not_strictly_chronological")
    if any(stamp % interval_ms for stamp in stamps):
        raise ValueError("misaligned_candle_timestamp")
    if any(right - left != interval_ms for left, right in zip(stamps, stamps[1:])):
        raise ValueError("candle_sequence_has_gap")
    last_closed_end = stamps[-1] + interval_ms
    if last_closed_end > now_ms:
        raise ValueError("candle_not_closed")
    age_ms = now_ms - last_closed_end
    if age_ms > interval_ms * max_age_intervals:
        raise ValueError("closed_candles_stale")
    return {
        "valid": True,
        "candle_count": len(stamps),
        "last_closed_candle_end_ms": last_closed_end,
        "age_ms": age_ms,
        "interval_ms": interval_ms,
    }

