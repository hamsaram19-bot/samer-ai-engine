"""Read-only construction of validated Toobit adaptive market snapshots."""
from __future__ import annotations

import re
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


def toobit_quote_kline_symbol(symbol: str) -> str:
    """Normalize Toobit contract aliases to the public quote-market symbol.

    Private futures APIs use BASE-SWAP-USDT, while public quote endpoints use
    BASEUSDT. The ticker feed may also prefix a quote symbol with TBV_.
    """
    normalized = str(symbol or "").strip().upper()
    if normalized.startswith("TBV_"):
        normalized = normalized[4:]
    if re.fullmatch(r"[A-Z0-9]+USDT", normalized):
        return normalized
    match = re.fullmatch(r"([A-Z0-9]+)-SWAP-USDT", normalized)
    if match:
        return f"{match.group(1)}USDT"
    raise ValueError("unsupported_toobit_symbol_for_quote_klines")
