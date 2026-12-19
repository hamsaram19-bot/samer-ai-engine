"""Fail-closed Toobit futures execution preflight.

This module deliberately has no HTTP client and cannot submit, cancel, or amend
exchange orders. It validates order intent locally while the live execution
capability remains unavailable.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import re
from typing import Any


class LiveExecutionBlocked(RuntimeError):
    """Raised for every attempt to use the unavailable live execution path."""


class InvalidOrderIntent(ValueError):
    """Raised when an order intent is malformed or violates exchange filters."""


@dataclass(frozen=True)
class ContractFilters:
    tick_size: Decimal
    step_size: Decimal
    min_qty: Decimal
    max_qty: Decimal
    min_notional: Decimal = Decimal("0")


@dataclass(frozen=True)
class PreparedOrder:
    symbol: str
    side: str
    order_type: str
    quantity: str
    price: str | None
    client_order_id: str


# These are source-code safety constants, not environment-controlled flags.
# They must remain false until a separately reviewed execution release.
LIVE_SUBMISSION_IMPLEMENTED = False
TESTNET_CERTIFIED = False
INDEPENDENT_KILL_SWITCH_CERTIFIED = False


def _decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise InvalidOrderIntent(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise InvalidOrderIntent(f"invalid_{field}") from None
    if not result.is_finite() or result <= 0:
        raise InvalidOrderIntent(f"invalid_{field}")
    return result


def normalize_futures_symbol(symbol: str) -> str:
    value = str(symbol or "").strip().upper()
    if value.startswith("TBV_"):
        value = value[4:]
    if re.fullmatch(r"[A-Z0-9]+USDT", value):
        value = f"{value[:-4]}-SWAP-USDT"
    if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", value):
        raise InvalidOrderIntent("invalid_futures_symbol")
    return value


def _floor_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0 or not step.is_finite():
        raise InvalidOrderIntent("invalid_exchange_step")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def prepare_order_intent(
    *,
    symbol: str,
    side: str,
    order_type: str,
    quantity: Any,
    client_order_id: str,
    filters: ContractFilters,
    price: Any | None = None,
    market_reference_price: Any | None = None,
) -> PreparedOrder:
    """Validate and normalize an order locally; this function never contacts Toobit."""
    normalized_symbol = normalize_futures_symbol(symbol)
    normalized_side = str(side or "").strip().upper()
    normalized_type = str(order_type or "").strip().upper()
    if normalized_side not in {"BUY", "SELL"}:
        raise InvalidOrderIntent("invalid_side")
    if normalized_type not in {"MARKET", "LIMIT"}:
        raise InvalidOrderIntent("invalid_order_type")

    cid = str(client_order_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", cid):
        raise InvalidOrderIntent("invalid_client_order_id")

    qty = _decimal(quantity, "quantity")
    qty = _floor_step(qty, filters.step_size)
    if qty < filters.min_qty or qty > filters.max_qty:
        raise InvalidOrderIntent("quantity_outside_exchange_filters")

    normalized_price: Decimal | None = None
    if normalized_type == "LIMIT":
        normalized_price = _decimal(price, "price")
        normalized_price = _floor_step(normalized_price, filters.tick_size)
        if normalized_price <= 0:
            raise InvalidOrderIntent("price_below_tick_size")
    elif price is not None:
        raise InvalidOrderIntent("market_order_must_not_include_limit_price")

    reference = normalized_price
    if normalized_type == "MARKET":
        reference = _decimal(market_reference_price, "market_reference_price")
    if reference is not None and qty * reference < filters.min_notional:
        raise InvalidOrderIntent("notional_below_exchange_minimum")

    return PreparedOrder(
        symbol=normalized_symbol,
        side=normalized_side,
        order_type=normalized_type,
        quantity=format(qty.normalize(), "f"),
        price=format(normalized_price.normalize(), "f") if normalized_price is not None else None,
        client_order_id=cid,
    )


class ToobitExecutionAdapter:
    """Intentionally inert adapter: all exchange mutations fail closed."""

    def __init__(self) -> None:
        self.blockers = (
            "LIVE_SUBMISSION_NOT_IMPLEMENTED",
            "TOOBIT_FUTURES_TESTNET_CERTIFICATION_UNAVAILABLE",
            "INDEPENDENT_KILL_SWITCH_NOT_CERTIFIED",
        )

    def prepare(self, **intent: Any) -> PreparedOrder:
        return prepare_order_intent(**intent)

    async def submit(self, order: PreparedOrder) -> None:
        # Keep this unconditional. Do not add a credential/env bypass here.
        raise LiveExecutionBlocked(",".join(self.blockers))

    async def cancel(self, symbol: str, client_order_id: str) -> None:
        raise LiveExecutionBlocked(",".join(self.blockers))
