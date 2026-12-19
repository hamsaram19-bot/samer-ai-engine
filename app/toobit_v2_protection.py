"""Toobit USDT-M V2 request preparation and attached-stop verification.

This module is deliberately transport-free: it never sends exchange requests.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import json
from typing import Any, Mapping
from urllib.parse import urlencode


class ToobitV2ValidationError(ValueError):
    pass


def _positive(value: Any, field: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ToobitV2ValidationError(f"invalid_{field}") from None
    if not number.is_finite() or number <= 0:
        raise ToobitV2ValidationError(f"invalid_{field}")
    return number


def _fmt(value: Decimal) -> str:
    return format(value.normalize(), "f")


def build_open_order_body(
    *,
    symbol: str,
    side: str,
    position_side: str,
    quantity: Any,
    stop_loss: Any,
    client_order_id: str,
    trigger_by: str = "MARK_PRICE",
    order_type: str = "MARKET",
    price: Any | None = None,
    stop_order_type: str = "MARKET",
) -> dict[str, str]:
    """Build a V2 opening-order JSON body with attached stop loss; no network I/O."""
    symbol = str(symbol or "").strip().upper()
    side = str(side or "").strip().upper()
    position_side = str(position_side or "").strip().upper()
    order_type = str(order_type or "").strip().upper()
    stop_order_type = str(stop_order_type or "").strip().upper()
    trigger_by = str(trigger_by or "").strip().upper()
    cid = str(client_order_id or "").strip()

    if not symbol.endswith("-SWAP-USDT"):
        raise ToobitV2ValidationError("invalid_usdtm_symbol")
    if side not in {"BUY", "SELL"} or position_side not in {"LONG", "SHORT"}:
        raise ToobitV2ValidationError("invalid_side_or_position_side")
    if (side, position_side) not in {("BUY", "LONG"), ("SELL", "SHORT")}:
        raise ToobitV2ValidationError("opening_side_position_mismatch")
    if order_type not in {"MARKET", "LIMIT"}:
        raise ToobitV2ValidationError("invalid_order_type")
    if stop_order_type not in {"MARKET", "LIMIT"}:
        raise ToobitV2ValidationError("invalid_stop_order_type")
    if trigger_by not in {"CONTRACT_PRICE", "MARK_PRICE"}:
        raise ToobitV2ValidationError("invalid_stop_trigger")
    if not cid or len(cid) > 36 or not all(c.isalnum() or c in "_-" for c in cid):
        raise ToobitV2ValidationError("invalid_client_order_id")

    qty = _positive(quantity, "quantity")
    stop = _positive(stop_loss, "stop_loss")
    body = {
        "symbol": symbol,
        "side": side,
        "positionSide": position_side,
        "type": order_type,
        "quantity": _fmt(qty),
        "newClientOrderId": cid,
        "stopLoss": _fmt(stop),
        "slTriggerBy": trigger_by,
        "slOrderType": stop_order_type,
        "category": "USDT",
    }
    if order_type == "LIMIT":
        limit_price = _positive(price, "price")
        body["price"] = _fmt(limit_price)
        body["timeInForce"] = "GTC"
    elif price is not None:
        raise ToobitV2ValidationError("market_order_must_not_include_price")

    return body


def sign_v2_json_request(
    *,
    api_key: str,
    api_secret: str,
    body: Mapping[str, Any],
    timestamp_ms: int,
    recv_window: int = 5000,
) -> dict[str, str]:
    """Return signed request metadata. The caller must send this exact compact body."""
    if not api_key or not api_secret or not api_key.isascii() or not api_secret.isascii():
        raise ToobitV2ValidationError("invalid_credentials_format")
    if isinstance(timestamp_ms, bool) or int(timestamp_ms) <= 0:
        raise ToobitV2ValidationError("invalid_timestamp")
    if isinstance(recv_window, bool) or int(recv_window) <= 0:
        raise ToobitV2ValidationError("invalid_recv_window")

    query = urlencode({"timestamp": int(timestamp_ms), "recvWindow": int(recv_window)})
    raw_body = json.dumps(dict(body), separators=(",", ":"), ensure_ascii=False)
    to_sign = query + raw_body
    signature = hmac.new(
        api_secret.encode("utf-8"), to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return {
        "query_string": f"{query}&signature={signature}",
        "body": raw_body,
        "X-BB-APIKEY": api_key,
        "Content-Type": "application/json",
    }


def attached_stop_loss_is_effective(
    rows: Any,
    *,
    symbol: str,
    closing_side: str,
    position_side: str,
    quantity: Any,
    stop_price: Any,
) -> bool:
    """True only for a matching, active Toobit TP/SL stop-loss row."""
    expected_qty = _positive(quantity, "quantity")
    expected_stop = _positive(stop_price, "stop_price")
    if not isinstance(rows, list):
        return False
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            if (
                str(row.get("symbol", "")).upper() == symbol.upper()
                and str(row.get("side", "")).upper() == closing_side.upper()
                and str(row.get("positionSide", "")).upper() == position_side.upper()
                and str(row.get("status", "")).upper() == "ORDER_NEW"
                and str(row.get("stopOrderType", "")).upper() == "STOP_LOSS"
                and Decimal(str(row.get("origQty"))) == expected_qty
                and Decimal(str(row.get("stopPrice"))) == expected_stop
            ):
                return True
        except (InvalidOperation, TypeError, ValueError):
            continue
    return False
