"""Dependency-injected read-only adapter for adaptive position audits.

This module deliberately owns no exchange client and cannot mutate orders.
Production wiring must inject authenticated read-only position and market readers.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from app.adaptive_position_audit import audit_adaptive_positions

PositionReader = Callable[[], Awaitable[list[Any]]]
MarketReader = Callable[[str], Awaitable[dict[str, Any]]]


def _position_snapshot(position: Any) -> dict[str, Any]:
    """Normalize dict- or object-shaped position values without retaining secrets."""
    fields = (
        "symbol", "side", "average_price", "mark_price", "unrealized_pnl",
        "stop_loss", "take_profit",
    )
    if isinstance(position, Mapping):
        result = {name: position.get(name) for name in fields}
    else:
        result = {name: getattr(position, name, None) for name in fields}
    if not result["symbol"] or not result["side"]:
        raise ValueError("invalid_position_snapshot")
    return result


async def run_read_only_adaptive_position_audit(
    *,
    positions_reader: PositionReader,
    market_reader: MarketReader,
    interval_ms: int = 900_000,
) -> dict[str, Any]:
    """Read positions and per-symbol candles/ATR, then return pure audit decisions.

    market_reader(symbol) must return normalized candles and positive ATR.
    Freshness is timestamped after the market read. Any read failure is fail-closed.
    """
    if not callable(positions_reader) or not callable(market_reader):
        raise ValueError("read_only_readers_required")
    if not isinstance(interval_ms, int) or isinstance(interval_ms, bool) or interval_ms <= 0:
        raise ValueError("invalid_interval_ms")

    raw_positions = await positions_reader()
    if not isinstance(raw_positions, (list, tuple)):
        raise ValueError("invalid_positions_snapshot")
    positions = [_position_snapshot(item) for item in raw_positions]
    symbols = sorted({str(item["symbol"]).upper() for item in positions})

    async def read_market(symbol: str) -> tuple[str, dict[str, Any] | None]:
        try:
            snapshot = await market_reader(symbol)
            if not isinstance(snapshot, dict):
                return symbol, None
            return symbol, {
                "candles": snapshot.get("candles"),
                "atr": snapshot.get("atr"),
                "interval_ms": interval_ms,
                "now_ms": int(time.time() * 1000),
            }
        except Exception:
            return symbol, None

    market_results = await asyncio.gather(*(read_market(symbol) for symbol in symbols))
    market_by_symbol = {symbol: data for symbol, data in market_results if data is not None}
    return audit_adaptive_positions(positions, market_by_symbol)
