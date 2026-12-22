"""Build conservative multi-timeframe reversal evidence from closed futures candles."""
from __future__ import annotations

import math
from typing import Any

_INTERVALS = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000}


def _ema(values: list[float], period: int) -> float:
    if len(values) < period or period <= 0:
        raise ValueError("insufficient_ema_history")
    alpha = 2.0 / (period + 1)
    result = values[0]
    for value in values[1:]:
        result = alpha * value + (1.0 - alpha) * result
    return result


def _adx(candles: list[dict[str, Any]], period: int = 14) -> float:
    if len(candles) < period * 2 + 1:
        raise ValueError("insufficient_adx_history")
    tr_values, plus_values, minus_values = [], [], []
    for previous, current in zip(candles, candles[1:]):
        high, low = float(current["high"]), float(current["low"])
        prev_close = float(previous["close"])
        up = high - float(previous["high"])
        down = float(previous["low"]) - low
        tr_values.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
        plus_values.append(up if up > down and up > 0 else 0.0)
        minus_values.append(down if down > up and down > 0 else 0.0)
    dx_values = []
    for i in range(period - 1, len(tr_values)):
        start = i - period + 1
        tr = sum(tr_values[start:i + 1])
        if tr <= 0:
            dx_values.append(0.0)
            continue
        plus_di = 100.0 * sum(plus_values[start:i + 1]) / tr
        minus_di = 100.0 * sum(minus_values[start:i + 1]) / tr
        denom = plus_di + minus_di
        dx_values.append(100.0 * abs(plus_di - minus_di) / denom if denom else 0.0)
    if len(dx_values) < period:
        raise ValueError("insufficient_adx_history")
    value = sum(dx_values[-period:]) / period
    if not math.isfinite(value):
        raise ValueError("invalid_adx")
    return value


def build_reversal_timeframe_evidence(
    candles_by_interval: dict[str, list[dict[str, Any]]], *, now_ms: int
) -> dict[str, dict[str, Any]]:
    """Require fresh, continuous, closed OHLCV candles for 5m/15m/1h."""
    if not isinstance(now_ms, int) or isinstance(now_ms, bool) or now_ms <= 0:
        raise ValueError("invalid_now_ms")
    if not isinstance(candles_by_interval, dict) or set(candles_by_interval) != set(_INTERVALS):
        raise ValueError("exact_5m_15m_1h_timeframes_required")
    result = {}
    for interval, interval_ms in _INTERVALS.items():
        candles = candles_by_interval[interval]
        if not isinstance(candles, list) or len(candles) < 50:
            raise ValueError(f"insufficient_{interval}_candles")
        times = [int(row["time"]) for row in candles]
        if times != sorted(set(times)) or any(b - a != interval_ms for a, b in zip(times, times[1:])):
            raise ValueError(f"invalid_{interval}_candle_sequence")
        if any(stamp % interval_ms for stamp in times):
            raise ValueError(f"misaligned_{interval}_candles")
        if times[-1] + interval_ms > now_ms:
            raise ValueError(f"unclosed_{interval}_candle")
        age_seconds = (now_ms - (times[-1] + interval_ms)) / 1000.0
        closes = [float(row["close"]) for row in candles]
        volumes = [float(row["volume"]) for row in candles]
        if not all(math.isfinite(x) and x > 0 for x in closes):
            raise ValueError(f"invalid_{interval}_close")
        if not all(math.isfinite(x) and x >= 0 for x in volumes):
            raise ValueError(f"invalid_{interval}_volume")
        average_volume = sum(volumes[-21:-1]) / 20.0
        if average_volume <= 0:
            raise ValueError(f"invalid_{interval}_volume_baseline")
        volume_ratio = volumes[-1] / average_volume
        result[interval] = {
            "fast_ema": _ema(closes[-60:], 9),
            "slow_ema": _ema(closes[-60:], 21),
            "adx": _adx(candles),
            "volume_ratio": volume_ratio,
            "closed_closes": closes[-3:],
            "age_seconds": age_seconds,
        }
    return result
