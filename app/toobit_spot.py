"""Independent Toobit Spot API adapter.

Live order submission is deliberately absent in this release. Supports public
metadata, authenticated account reads, and Toobit's non-executing orderTest.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import time
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any, Mapping
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Header, HTTPException

BASE_URL = "https://api.toobit.com"
TIMEOUT = httpx.Timeout(12.0, connect=5.0)
router = APIRouter()
_SYMBOL = re.compile(r"^[A-Z0-9]{5,24}$")


class SpotAdapterError(RuntimeError):
    pass


def _credentials() -> tuple[str, str]:
    key = "".join(c for c in os.getenv("TOOBIT_LIVE_API_KEY", "") if c not in " \t\r\n")
    secret = "".join(c for c in os.getenv("TOOBIT_LIVE_API_SECRET", "") if c not in " \t\r\n")
    if not key or not secret or not key.isascii() or not secret.isascii():
        raise SpotAdapterError("spot_api_credentials_unavailable")
    return key, secret


def _authorize(value: str | None) -> None:
    from app.internal_auth import internal_token_is_configured, valid_internal_bearer
    token = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
    if not internal_token_is_configured(token) or not valid_internal_bearer(token, value):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _signed_params(params: Mapping[str, Any], secret: str, now_ms: int | None = None) -> list[tuple[str, str]]:
    pairs = [(str(k), str(v)) for k, v in params.items() if v is not None]
    pairs.extend([("recvWindow", "5000"), ("timestamp", str(now_ms or int(time.time() * 1000)))])
    payload = urlencode(pairs)
    signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    pairs.append(("signature", signature))
    return pairs


async def _request(method: str, path: str, params: Mapping[str, Any] | None = None,
                   *, signed: bool = False) -> Any:
    headers: dict[str, str] = {}
    pairs = [(str(k), str(v)) for k, v in (params or {}).items() if v is not None]
    if signed:
        key, secret = _credentials()
        headers["X-BB-APIKEY"] = key
        pairs = _signed_params(dict(pairs), secret)
    try:
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=TIMEOUT) as client:
            if method == "GET":
                response = await client.get(path, params=pairs, headers=headers)
            elif method == "POST":
                headers["Content-Type"] = "application/x-www-form-urlencoded"
                response = await client.post(path, content=urlencode(pairs), headers=headers)
            else:
                raise SpotAdapterError("unsupported_spot_method")
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict) and data.get("code") not in (None, 0, "0", 200, "200"):
            raise SpotAdapterError("toobit_spot_api_rejected")
        return data
    except httpx.HTTPStatusError as exc:
        raise SpotAdapterError(f"toobit_spot_http_{exc.response.status_code}") from None
    except (httpx.RequestError, ValueError):
        raise SpotAdapterError("toobit_spot_transport_or_response_error") from None


def _decimal(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise SpotAdapterError(f"invalid_{field}") from None
    if not result.is_finite() or result <= 0:
        raise SpotAdapterError(f"invalid_{field}")
    return result


def _symbol_row(exchange_info: Any, symbol: str) -> dict[str, Any]:
    if not _SYMBOL.fullmatch(symbol):
        raise SpotAdapterError("invalid_spot_symbol")
    rows = exchange_info.get("symbols") if isinstance(exchange_info, dict) else None
    if not isinstance(rows, list):
        raise SpotAdapterError("spot_exchange_info_unavailable")
    for row in rows:
        if isinstance(row, dict) and row.get("symbol") == symbol:
            if str(row.get("status", "TRADING")).upper() not in {"TRADING", "1"}:
                raise SpotAdapterError("spot_symbol_not_trading")
            return row
    raise SpotAdapterError("spot_symbol_not_found")


def prepare_spot_order(exchange_info: Any, *, symbol: str, side: str, order_type: str,
                       quantity: Any, price: Any = None, time_in_force: str = "GTC") -> dict[str, str]:
    symbol, side, order_type = symbol.upper(), side.upper(), order_type.upper()
    if side not in {"BUY", "SELL"} or order_type not in {"LIMIT", "MARKET", "LIMIT_MAKER"}:
        raise SpotAdapterError("unsupported_spot_order")
    row = _symbol_row(exchange_info, symbol)
    filters = {f.get("filterType"): f for f in row.get("filters", []) if isinstance(f, dict)}
    qty = _decimal(quantity, "quantity")
    if order_type != "MARKET" or side != "BUY":
        lot = filters.get("LOT_SIZE", {})
        step = _decimal(lot.get("stepSize", "0.00000001"), "step_size")
        min_qty = _decimal(lot.get("minQty", step), "min_quantity")
        max_qty = _decimal(lot.get("maxQty", "1e50"), "max_quantity")
        rounded = (qty / step).to_integral_value(rounding=ROUND_DOWN) * step
        if rounded < min_qty or rounded > max_qty or rounded != qty:
            raise SpotAdapterError("spot_quantity_violates_lot_size")
        qty = rounded
    result = {"symbol": symbol, "side": side, "type": order_type, "quantity": format(qty, "f")}
    if order_type in {"LIMIT", "LIMIT_MAKER"}:
        px = _decimal(price, "price")
        pf = filters.get("PRICE_FILTER", {})
        tick = _decimal(pf.get("tickSize", "0.00000001"), "tick_size")
        min_price = _decimal(pf.get("minPrice", tick), "min_price")
        max_price = _decimal(pf.get("maxPrice", "1e50"), "max_price")
        rounded_px = (px / tick).to_integral_value(rounding=ROUND_DOWN) * tick
        if rounded_px < min_price or rounded_px > max_price or rounded_px != px:
            raise SpotAdapterError("spot_price_violates_price_filter")
        result["price"] = format(rounded_px, "f")
        if time_in_force not in {"GTC", "IOC", "FOK"}:
            raise SpotAdapterError("invalid_time_in_force")
        result["timeInForce"] = time_in_force
    elif price is not None:
        raise SpotAdapterError("market_order_must_not_include_price")
    # Enforce exchange minimum notional wherever it can be calculated exactly.
    notional_filter = filters.get("MIN_NOTIONAL") or filters.get("NOTIONAL") or {}
    min_notional_raw = notional_filter.get("minNotional", notional_filter.get("minNotionalValue"))
    if min_notional_raw not in (None, ""):
        min_notional = _decimal(min_notional_raw, "min_notional")
        if order_type == "MARKET" and side == "BUY":
            calculated_notional = qty  # Toobit MARKET BUY quantity is quote spend.
        elif order_type in {"LIMIT", "LIMIT_MAKER"}:
            calculated_notional = qty * Decimal(result["price"])
        else:
            calculated_notional = None  # MARKET SELL needs a fresh executable bid to estimate quote value.
        if calculated_notional is not None and calculated_notional < min_notional:
            raise SpotAdapterError("spot_order_below_min_notional")
    # MARKET SELL notional is checked by the live preflight against fresh bid depth.
    return result


@router.get("/api/private/toobit/spot/exchange-info")
async def spot_exchange_info(authorization: str | None = Header(default=None)):
    _authorize(authorization)
    try:
        return await _request("GET", "/api/v1/exchangeInfo")
    except SpotAdapterError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@router.get("/api/private/toobit/spot/account")
async def spot_account(authorization: str | None = Header(default=None)):
    _authorize(authorization)
    try:
        return await _request("GET", "/api/v1/account", signed=True)
    except SpotAdapterError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@router.post("/api/private/toobit/spot/order-test")
async def spot_order_test(payload: dict[str, Any], authorization: str | None = Header(default=None)):
    _authorize(authorization)
    try:
        info = await _request("GET", "/api/v1/exchangeInfo")
        order = prepare_spot_order(
            info, symbol=str(payload.get("symbol", "")), side=str(payload.get("side", "")),
            order_type=str(payload.get("type", "")), quantity=payload.get("quantity"),
            price=payload.get("price"), time_in_force=str(payload.get("timeInForce", "GTC")),
        )
        return {"mode": "SPOT_ORDER_TEST", "live_order_submitted": False,
                "result": await _request("POST", "/api/v1/spot/orderTest", order, signed=True)}
    except SpotAdapterError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get("/api/private/toobit/spot/status")
async def spot_engine_status(authorization: str | None = Header(default=None)):
    _authorize(authorization)
    return {
        "engine": "SAMER_TOOBIT_SPOT",
        "independent_from_futures": True,
        "public_exchange_metadata": True,
        "authenticated_account_read": True,
        "exchange_order_test": True,
        "live_order_submission": False,
        "live_order_submission_reason": "separate_safety_release_required",
    }
