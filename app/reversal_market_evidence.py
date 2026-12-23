"""Build conservative multi-timeframe reversal evidence from closed futures candles."""
from __future__ import annotations

import math
from typing import Any

_INTERVALS = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000}
# A closed candle can be almost one full interval old when the next
# higher-timeframe candle has not closed yet. Allow one interval plus a
# small bounded publication grace; reject anything older.
_PUBLICATION_GRACE_MS = 30_000


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"invalid_{field}")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"invalid_{field}") from None
    if not math.isfinite(result):
        raise ValueError(f"invalid_{field}")
    return result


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
        high, low = current["_high"], current["_low"]
        prev_close = previous["_close"]
        up = high - previous["_high"]
        down = previous["_low"] - low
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
    """Require fresh, continuous, closed, internally consistent OHLCV candles."""
    if not isinstance(now_ms, int) or isinstance(now_ms, bool) or now_ms <= 0:
        raise ValueError("invalid_now_ms")
    if not isinstance(candles_by_interval, dict) or set(candles_by_interval) != set(_INTERVALS):
        raise ValueError("exact_5m_15m_1h_timeframes_required")
    result = {}
    for interval, interval_ms in _INTERVALS.items():
        candles = candles_by_interval[interval]
        if not isinstance(candles, list) or len(candles) < 50:
            raise ValueError(f"insufficient_{interval}_candles")
        normalized = []
        times = []
        for row in candles:
            if not isinstance(row, dict):
                raise ValueError(f"invalid_{interval}_candle")
            raw_time = row.get("time")
            if isinstance(raw_time, bool) or raw_time is None:
                raise ValueError(f"invalid_{interval}_candle_time")
            try:
                stamp = int(raw_time)
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"invalid_{interval}_candle_time") from None
            if isinstance(raw_time, float) and not raw_time.is_integer():
                raise ValueError(f"invalid_{interval}_candle_time")
            values = {
                key: _number(row.get(key), f"{interval}_{key}")
                for key in ("open", "high", "low", "close", "volume")
            }
            if any(values[key] <= 0 for key in ("open", "high", "low", "close")):
                raise ValueError(f"invalid_{interval}_ohlc")
            if values["volume"] < 0:
                raise ValueError(f"invalid_{interval}_volume")
            if (values["high"] < max(values["open"], values["close"], values["low"])
                    or values["low"] > min(values["open"], values["close"], values["high"])):
                raise ValueError(f"invalid_{interval}_ohlc")
            times.append(stamp)
            normalized.append({
                "_high": values["high"], "_low": values["low"],
                "_close": values["close"], "_volume": values["volume"],
            })
        if times != sorted(set(times)) or any(b - a != interval_ms for a, b in zip(times, times[1:])):
            raise ValueError(f"invalid_{interval}_candle_sequence")
        if any(stamp % interval_ms for stamp in times):
            raise ValueError(f"misaligned_{interval}_candles")
        if times[-1] + interval_ms > now_ms:
            raise ValueError(f"unclosed_{interval}_candle")
        age_seconds = (now_ms - (times[-1] + interval_ms)) / 1000.0
        max_age_ms = interval_ms + _PUBLICATION_GRACE_MS
        age_ms = now_ms - (times[-1] + interval_ms)
        if age_ms < 0 or age_ms > max_age_ms:
            raise ValueError(f"stale_{interval}_candles")
        closes = [row["_close"] for row in normalized]
        volumes = [row["_volume"] for row in normalized]
        average_volume = sum(volumes[-21:-1]) / 20.0
        if average_volume <= 0:
            raise ValueError(f"invalid_{interval}_volume_baseline")
        volume_ratio = volumes[-1] / average_volume
        result[interval] = {
            "fast_ema": _ema(closes[-60:], 9),
            "slow_ema": _ema(closes[-60:], 21),
            "adx": _adx(normalized),
            "volume_ratio": volume_ratio,
            "closed_closes": closes[-3:],
            "age_seconds": age_seconds,
        }
    return result
