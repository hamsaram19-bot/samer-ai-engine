"""Non-executing validation for proposed Toobit USDT-M Futures order intents.

This module never signs, sends, queues, or persists exchange orders.
"""
from decimal import Decimal, InvalidOperation
import re
from typing import Any

_SYMBOL = re.compile(r"^[A-Z0-9]+-SWAP-USDT$")
_SIDES = {"BUY", "SELL"}
_TYPES = {"MARKET", "LIMIT"}


def _positive_decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field} must be a positive decimal")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"{field} must be a positive decimal") from None
    if not number.is_finite() or number <= 0:
        raise ValueError(f"{field} must be a positive finite decimal")
    return number


def validate_futures_order_intent(
    symbol: str,
    side: str,
    order_type: str,
    quantity: Any,
    price: Any = None,
) -> dict[str, Any]:
    """Validate a proposed order's basic shape without enabling execution.

    Exchange-specific tick sizes, quantity steps, minimum notionals, margin,
    position mode and account permissions are deliberately not inferred here.
    """
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_side = str(side or "").strip().upper()
    normalized_type = str(order_type or "").strip().upper()

    if not _SYMBOL.fullmatch(normalized_symbol):
        raise ValueError("symbol must be a canonical Toobit USDT-M Futures symbol")
    if normalized_side not in _SIDES:
        raise ValueError("side must be BUY or SELL")
    if normalized_type not in _TYPES:
        raise ValueError("order_type must be MARKET or LIMIT")

    qty = _positive_decimal(quantity, "quantity")
    normalized_price = None
    if normalized_type == "LIMIT":
        normalized_price = _positive_decimal(price, "price")
    elif price is not None:
        raise ValueError("price must be omitted for MARKET orders")

    return {
        "validated": True,
        "execution_allowed": False,
        "exchange": "TOOBIT",
        "market": "USDT_M_FUTURES",
        "symbol": normalized_symbol,
        "side": normalized_side,
        "type": normalized_type,
        "quantity": format(qty, "f"),
        "price": format(normalized_price, "f") if normalized_price is not None else None,
        "live_order_submitted": False,
        "limitations": [
            "No exchange request was made",
            "Exchange precision and minimum-notional filters are not checked",
            "Account permissions, margin and position mode are not checked",
            "Live execution is disabled",
        ],
    }
