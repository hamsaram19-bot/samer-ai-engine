"""Read-only construction of validated Toobit adaptive market snapshots."""
from __future__ import annotations

from typing import Any

from app.adaptive_market_analysis import (
    calculate_atr_from_closed_candles,
    validate_closed_candle_sequence,
)


def build_adaptive_market_snapshot(
    candles: list[dict[str, Any]],
    *,
    interval_ms: int,
    now_ms: int,
    atr_period: int = 14,
) -> dict[str, Any]:
    """Validate closed-bar continuity/freshness, then calculate ATR from OHLC."""
    quality = validate_closed_candle_sequence(
        candles, interval_ms=interval_ms, now_ms=now_ms
    )
    atr = calculate_atr_from_closed_candles(candles, period=atr_period)
    return {
        "candles": candles,
        "atr": atr,
        "interval_ms": interval_ms,
        "now_ms": now_ms,
        "candle_quality": quality,
        "source": "TOOBIT_PUBLIC_CLOSED_KLINES",
        "read_only": True,
    }
