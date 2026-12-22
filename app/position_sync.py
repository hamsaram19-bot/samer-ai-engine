"""Strict parser for read-only Toobit USDT-M position snapshots.

This module does not perform HTTP requests, persist account data, or place orders.
All quantities remain in exchange contract units; conversion requires exchangeInfo.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
from typing import Any


class PositionSnapshotError(ValueError):
    """Raised when an exchange position snapshot is malformed."""


@dataclass(frozen=True)
class FuturesPosition:
    symbol: str
    side: str
    contracts: Decimal
    available_contracts: Decimal
    average_price: Decimal
    mark_price: Decimal
    unrealized_pnl: Decimal
    leverage: Decimal
    margin_type: str
    realized_pnl: Decimal = Decimal("0")
    unrealized_pnl_reported: bool = False
    realized_pnl_reported: bool = False


def _number(row: dict[str, Any], key: str, *, allow_zero: bool = True) -> Decimal:
    value = row.get(key)
    if isinstance(value, bool) or value is None:
        raise PositionSnapshotError(f"invalid_{key}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise PositionSnapshotError(f"invalid_{key}") from None
    if not result.is_finite() or result < 0 or (not allow_zero and result == 0):
        raise PositionSnapshotError(f"invalid_{key}")
    return result


def _signed_number(row: dict[str, Any], key: str) -> Decimal:
    value = row.get(key, "0")
    if isinstance(value, bool) or value is None:
        raise PositionSnapshotError(f"invalid_{key}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise PositionSnapshotError(f"invalid_{key}") from None
    if not result.is_finite():
        raise PositionSnapshotError(f"invalid_{key}")
    return result


def parse_futures_positions(payload: Any) -> tuple[FuturesPosition, ...]:
    """Parse GET /api/v1/futures/positions response without guessing units."""
    if not isinstance(payload, list):
        raise PositionSnapshotError("positions_payload_must_be_list")
    parsed: list[FuturesPosition] = []
    seen: set[tuple[str, str]] = set()
    for row in payload:
        if not isinstance(row, dict):
            raise PositionSnapshotError("position_row_must_be_object")
        symbol = str(row.get("symbol") or "").strip().upper()
        side = str(row.get("side") or "").strip().upper()
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", symbol):
            raise PositionSnapshotError("invalid_position_symbol")
        if side not in {"LONG", "SHORT"}:
            raise PositionSnapshotError("invalid_position_side")
        identity = (symbol, side)
        if identity in seen:
            raise PositionSnapshotError("duplicate_position")
        seen.add(identity)

        contracts = _number(row, "position")
        available = _number(row, "available")
        if available > contracts:
            raise PositionSnapshotError("available_exceeds_position")
        if contracts == 0:
            continue
        margin_type = str(row.get("marginType") or "").strip().upper()
        if margin_type not in {"ISOLATED", "CROSSED", "CROSS"}:
            raise PositionSnapshotError("invalid_margin_type")
        parsed.append(FuturesPosition(
            symbol=symbol,
            side=side,
            contracts=contracts,
            available_contracts=available,
            average_price=_number(row, "avgPrice", allow_zero=False),
            mark_price=_number(row, "markPrice", allow_zero=False),
            unrealized_pnl=_signed_number(row, "unrealizedPnL"),
            leverage=_number(row, "leverage", allow_zero=False),
            margin_type=margin_type,
            realized_pnl=_signed_number(row, "realizedPnL"),
            unrealized_pnl_reported=("unrealizedPnL" in row and row.get("unrealizedPnL") is not None),
            realized_pnl_reported=("realizedPnL" in row and row.get("realizedPnL") is not None),
        ))
    return tuple(parsed)
