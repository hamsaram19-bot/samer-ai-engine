"""Pure read-only comparison of exchange positions with a local position projection.

No network, credentials, persistence, or order mutations are performed here.
Expected quantities must already be projected into the exchange's contract units
and keyed by (canonical_symbol, LONG|SHORT); this module never guesses side
semantics or converts contract units.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Mapping

from app.position_sync import FuturesPosition


class PositionReconciliationError(ValueError):
    """Raised when a local projection is ambiguous or malformed."""


def _quantity(value: object) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise PositionReconciliationError("invalid_expected_contracts")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise PositionReconciliationError("invalid_expected_contracts") from None
    if not result.is_finite() or result < 0:
        raise PositionReconciliationError("invalid_expected_contracts")
    return result


def compare_position_snapshots(
    exchange_positions: tuple[FuturesPosition, ...],
    expected_contracts: Mapping[tuple[str, str], object],
    *,
    tolerance: Decimal = Decimal("0"),
) -> dict:
    """Compare exchange contract quantities to a caller-supplied local projection."""
    if not isinstance(tolerance, Decimal) or not tolerance.is_finite() or tolerance < 0:
        raise PositionReconciliationError("invalid_tolerance")

    exchange: dict[tuple[str, str], Decimal] = {}
    for position in exchange_positions:
        key = (position.symbol, position.side)
        if key in exchange:
            raise PositionReconciliationError("duplicate_exchange_position")
        exchange[key] = position.contracts

    expected: dict[tuple[str, str], Decimal] = {}
    for key, raw_quantity in expected_contracts.items():
        if (
            not isinstance(key, tuple) or len(key) != 2
            or not isinstance(key[0], str) or not isinstance(key[1], str)
            or not key[0] or key[1] not in {"LONG", "SHORT"}
        ):
            raise PositionReconciliationError("invalid_expected_position_key")
        normalized_key = (key[0].strip().upper(), key[1])
        if normalized_key in expected:
            raise PositionReconciliationError("duplicate_expected_position")
        expected[normalized_key] = _quantity(raw_quantity)

    discrepancies = []
    for symbol, side in sorted(set(exchange) | set(expected)):
        actual = exchange.get((symbol, side), Decimal("0"))
        projected = expected.get((symbol, side), Decimal("0"))
        difference = actual - projected
        if abs(difference) > tolerance:
            discrepancies.append({
                "symbol": symbol,
                "side": side,
                "exchange_contracts": str(actual),
                "local_contracts": str(projected),
                "difference_contracts": str(difference),
            })

    return {
        "status": "MATCH" if not discrepancies else "MISMATCH",
        "exchange_positions_count": len(exchange),
        "local_positions_count": len(expected),
        "discrepancies": discrepancies,
        "units": "CONTRACTS",
    }
