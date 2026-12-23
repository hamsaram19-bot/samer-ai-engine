"""Dependency-injected read-only adapter for adaptive position audits.

Position and protection snapshots are read independently and joined by exact
(symbol, side) identity. No exchange client or mutation method exists here.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from app.adaptive_position_audit import audit_adaptive_positions

PositionReader = Callable[[], Awaitable[Any]]
ProtectionReader = Callable[[], Awaitable[dict[str, Any]]]
MarketReader = Callable[[str], Awaitable[dict[str, Any]]]


def _value(record: Any, name: str, default: Any = None) -> Any:
    return record.get(name, default) if isinstance(record, Mapping) else getattr(record, name, default)


def _position_snapshot(position: Any) -> dict[str, Any]:
    """Normalize the actual private positions endpoint's field names."""
    symbol = _value(position, "symbol")
    side = _value(position, "side")
    result = {
        "symbol": symbol,
        "side": side,
        "average_price": _value(position, "average_price"),
        "mark_price": _value(position, "mark_price"),
        "unrealized_pnl": _value(position, "unrealized_pnl", "0"),
        "contracts": _value(position, "contracts"),
        "available_contracts": _value(position, "available_contracts"),
        "stop_loss": None,
        "take_profit": None,
        "protection_verified": False,
    }
    if not symbol or not side:
        raise ValueError("invalid_position_snapshot")
    return result


async def run_read_only_adaptive_position_audit(
    *,
    positions_reader: PositionReader,
    protection_reader: ProtectionReader,
    market_reader: MarketReader,
    interval_ms: int = 900_000,
) -> dict[str, Any]:
    """Read positions, exchange-confirmed protection, and market data.

    Protection reader must return the read-only Toobit protection-audit response.
    Only exact symbol+side rows with both full-coverage flags and FULLY_PROTECTED
    status are accepted. Missing, duplicate, or ambiguous data fails closed.
    """
    if not all(callable(reader) for reader in (positions_reader, protection_reader, market_reader)):
        raise ValueError("read_only_readers_required")
    if not isinstance(interval_ms, int) or isinstance(interval_ms, bool) or interval_ms <= 0:
        raise ValueError("invalid_interval_ms")

    raw_positions = await positions_reader()
    if isinstance(raw_positions, Mapping):
        raw_positions = raw_positions.get("positions")
    if not isinstance(raw_positions, (list, tuple)):
        raise ValueError("invalid_positions_snapshot")
    positions = [_position_snapshot(item) for item in raw_positions]

    protection_snapshot = await protection_reader()
    if not isinstance(protection_snapshot, Mapping) or not isinstance(protection_snapshot.get("results"), list):
        raise ValueError("invalid_protection_snapshot")
    protection_index: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for item in protection_snapshot["results"]:
        if isinstance(item, Mapping):
            key = (str(item.get("symbol", "")).upper(), str(item.get("side", "")).upper())
            protection_index.setdefault(key, []).append(item)

    for position in positions:
        key = (str(position["symbol"]).upper(), str(position["side"]).upper())
        matches = protection_index.get(key, [])
        if len(matches) != 1:
            continue
        item = matches[0]
        if (
            item.get("status") != "FULLY_PROTECTED"
            or item.get("stop_loss_active") is not True
            or item.get("take_profit_active") is not True
            or item.get("stop_loss_full_coverage_count") != 1
            or item.get("take_profit_full_coverage_count") != 1
        ):
            continue
        # The protection audit is a separate exchange snapshot. Never join it
        # to a position if its quantity changed between the two reads.
        try:
            from decimal import Decimal, InvalidOperation
            position_qty = Decimal(str(position.get("contracts")))
            position_available = Decimal(str(position.get("available_contracts")))
            audited_qty = Decimal(str(item.get("contracts")))
            audited_available = Decimal(str(item.get("available_contracts")))
            if not all(value.is_finite() for value in (
                position_qty, position_available, audited_qty, audited_available
            )):
                continue
            if (
                position_qty <= 0 or position_available != position_qty
                or audited_qty != position_qty
                or audited_available != position_available
            ):
                continue
            stop_price = Decimal(str(item.get("stop_loss_price")))
            target_price = Decimal(str(item.get("take_profit_price")))
            if not stop_price.is_finite() or not target_price.is_finite() or stop_price <= 0 or target_price <= 0:
                continue
        except (InvalidOperation, ValueError, TypeError):
            continue
        position["stop_loss"] = str(stop_price)
        position["take_profit"] = str(target_price)
        position["protection_verified"] = True

    from decimal import Decimal, InvalidOperation
    eligible_symbols = set()
    for item in positions:
        if item.get("protection_verified") is not True:
            continue
        try:
            contracts = Decimal(str(item.get("contracts")))
            available = Decimal(str(item.get("available_contracts")))
            if contracts.is_finite() and available.is_finite() and contracts > 0 and contracts == available:
                eligible_symbols.add(str(item["symbol"]).upper())
        except (InvalidOperation, ValueError, TypeError):
            continue
    symbols = sorted(eligible_symbols)

    async def read_market(symbol: str) -> tuple[str, dict[str, Any] | None]:
        try:
            snapshot = await market_reader(symbol)
            if not isinstance(snapshot, Mapping):
                return symbol, None
            return symbol, {
                "candles": snapshot.get("candles"),
                "atr": snapshot.get("atr"),
                "interval_ms": interval_ms,
                "now_ms": int(time.time() * 1000),
                "reversal_timeframes": snapshot.get("reversal_timeframes"),
                "spread_pct": snapshot.get("spread_pct"),
                "funding_rate_pct": snapshot.get("funding_rate_pct"),
            }
        except Exception:
            return symbol, None

    market_results = await asyncio.gather(*(read_market(symbol) for symbol in symbols))
    market_by_symbol = {symbol: data for symbol, data in market_results if data is not None}
    result = audit_adaptive_positions(positions, market_by_symbol)
    return result
