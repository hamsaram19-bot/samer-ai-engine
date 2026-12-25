"""Read-only construction of validated Toobit adaptive market snapshots."""
from __future__ import annotations

import math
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


def toobit_quote_kline_symbol(futures_symbol: str) -> str:
    """Convert canonical BASE-SWAP-USDT futures IDs to public BASEUSDT."""
    normalized = str(futures_symbol or "").strip().upper()
    match = re.fullmatch(r"([A-Z0-9]+)-SWAP-USDT", normalized)
    if not match:
        raise ValueError("unsupported_toobit_futures_symbol_for_klines")
    return f"{match.group(1)}USDT"


def toobit_public_quote_symbol(symbol: str) -> str:
    """Normalize canonical contracts, quote symbols, and TBV_ ticker aliases."""
    normalized = str(symbol or "").strip().upper()
    if normalized.startswith("TBV_"):
        normalized = normalized[4:]
    if re.fullmatch(r"[A-Z0-9]+USDT", normalized):
        return normalized
    return toobit_quote_kline_symbol(normalized)

def summarize_traded_volume(candles: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate that a research candle set contains actual traded-volume observations."""
    if not isinstance(candles, list) or not candles:
        raise ValueError("toobit_contract_kline_volume_unavailable")
    volumes = []
    for candle in candles:
        if not isinstance(candle, dict):
            raise ValueError("invalid_toobit_contract_kline_volume")
        value = candle.get("volume")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("invalid_toobit_contract_kline_volume")
        volume = float(value)
        if not math.isfinite(volume) or volume < 0:
            raise ValueError("invalid_toobit_contract_kline_volume")
        volumes.append(volume)
    nonzero = sum(1 for value in volumes if value > 0)
    if nonzero == 0:
        raise ValueError("toobit_contract_kline_volume_unavailable")
    return {
        "candles": len(volumes),
        "nonzero_volume_candles": nonzero,
        "zero_volume_candles": len(volumes) - nonzero,
        "max_base_volume": max(volumes),
        "source": "TOOBIT_USDT_M_CONTRACT_KLINE_BASE_VOLUME",
    }


def normalize_toobit_mark_price_klines(
    payload: Any,
    *,
    interval_ms: int,
    now_ms: int,
    limit: int,
) -> list[dict[str, Any]]:
    """Normalize Toobit's futures mark-price candle response to closed OHLC rows."""
    if (not isinstance(interval_ms, int) or isinstance(interval_ms, bool) or interval_ms <= 0
            or not isinstance(now_ms, int) or isinstance(now_ms, bool) or now_ms <= 0
            or not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0):
        raise ValueError("invalid_mark_price_kline_request")
    if isinstance(payload, dict):
        if payload.get("code") not in (None, 200, "200"):
            raise ValueError("toobit_mark_price_kline_rejected")
        rows = payload.get("data")
    else:
        rows = payload
    if not isinstance(rows, list):
        raise ValueError("invalid_toobit_mark_price_kline_payload")

    candles: dict[int, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            stamp = int(row.get("time", row.get("curId")))
            open_price = float(row["open"])
            high_price = float(row["high"])
            low_price = float(row["low"])
            close_price = float(row["close"])
            volume = float(row.get("volume", 0) or 0)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        values = (open_price, high_price, low_price, close_price, volume)
        if (stamp < 0 or stamp + interval_ms > now_ms
                or not all(math.isfinite(value) for value in values)
                or min(open_price, high_price, low_price, close_price) <= 0
                or volume < 0
                or high_price < max(open_price, close_price, low_price)
                or low_price > min(open_price, close_price, high_price)):
            continue
        candles[stamp] = {
            "time": stamp, "open": open_price, "high": high_price,
            "low": low_price, "close": close_price, "volume": volume,
        }
    return [candles[stamp] for stamp in sorted(candles)][-limit:]
