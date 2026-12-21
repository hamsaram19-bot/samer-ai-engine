"""Read-only Toobit V2 audit for effective attached USDT-M TP/SL orders."""
from __future__ import annotations

from datetime import datetime, timezone
import asyncio
import hashlib
import logging
import hmac
import os
import re
import time
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Header, HTTPException, Query, Response

from app.toobit_tpsl_lifecycle import (
    ProtectionVerificationError,
    verify_effective_stop_loss_from_exchange,
    verify_effective_take_profit_from_exchange,
)
from app.toobit_v2_order_client import ToobitV2OrderClient, ToobitV2OrderError
from app.internal_auth import internal_token_is_configured, valid_internal_bearer

TOOBIT_BASE = "https://api.toobit.com"
router = APIRouter()
logger = logging.getLogger("samer.toobit.readonly")
SYMBOL_RE = re.compile(r"^[A-Z0-9]+-SWAP-USDT$")
_OPEN_TPSL_CACHE_TTL_SECONDS = 1.5
_OPEN_TPSL_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_OPEN_TPSL_CACHE_LOCK = asyncio.Lock()


async def _cached_open_tpsl_payload(
    client: ToobitV2OrderClient, api_key: str, api_secret: str
) -> dict[str, Any]:
    """Share one short-lived all-symbol exchange snapshot across dashboard reads."""
    cache_key = hashlib.sha256((api_key + "\\0" + api_secret).encode("utf-8")).hexdigest()
    cached = _OPEN_TPSL_CACHE.get(cache_key)
    if cached is not None and cached[0] > time.monotonic():
        return {**cached[1], "data": [dict(row) for row in cached[1]["data"]]}

    async with _OPEN_TPSL_CACHE_LOCK:
        cached = _OPEN_TPSL_CACHE.get(cache_key)
        if cached is not None and cached[0] > time.monotonic():
            return {**cached[1], "data": [dict(row) for row in cached[1]["data"]]}
        payload = await client.list_open_algo_orders_all(
            symbol=None, page_size=1000, max_pages=20
        )
        # Validate the full snapshot before caching; partial or malformed data
        # must never be presented as a successful protection audit.
        rows = parse_open_tpsl_payload(payload)
        normalized = {**payload, "data": rows}
        _OPEN_TPSL_CACHE[cache_key] = (
            time.monotonic() + _OPEN_TPSL_CACHE_TTL_SECONDS,
            normalized,
        )
        return {**normalized, "data": [dict(row) for row in rows]}


def signed_v2_query(api_secret: str, params: dict[str, object]) -> str:
    """Sign the exact URL-encoded query used by a V2 GET request."""
    if not api_secret or not api_secret.isascii():
        raise ValueError("invalid_api_secret")
    query = urlencode(params)
    signature = hmac.new(
        api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{query}&signature={signature}"


def parse_open_tpsl_payload(payload: object) -> list[dict[str, str]]:
    """Return only documented, non-secret fields from the V2 open TP/SL list."""
    if not isinstance(payload, dict) or payload.get("code") != 200:
        raise ValueError("unexpected_exchange_response")
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise ValueError("unexpected_exchange_data")
    result: list[dict[str, str]] = []
    allowed = (
        "orderId", "clientOrderId", "symbol", "type", "side",
        "positionSide", "status", "stopPrice", "triggerBy",
        "stopOrderType", "stopType", "origQty",
    )
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("unexpected_order_row")
        if str(row.get("status", "")).upper() != "ORDER_NEW":
            continue
        if str(row.get("stopOrderType", "")).upper() not in {"STOP_LOSS", "TAKE_PROFIT"}:
            continue
        result.append({key: str(row[key]) for key in allowed if row.get(key) is not None})
    return result


@router.get("/api/private/toobit/open-tpsl/{symbol}")
async def toobit_open_tpsl_readonly(
    symbol: str,
    response: Response,
    authorization: str | None = Header(default=None),
):
    """Read effective attached TP/SL orders for one USDT-M contract; no order mutation."""
    normalized = str(symbol or "").strip().upper()
    if not SYMBOL_RE.fullmatch(normalized):
        raise HTTPException(status_code=400, detail="Invalid Toobit USDT-M futures symbol")

    internal_token = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
    if not internal_token_is_configured(internal_token):
        raise HTTPException(status_code=503, detail="Private Toobit audit is not configured")
    if not valid_internal_bearer(internal_token, authorization):
        raise HTTPException(status_code=401, detail="Unauthorized")

    api_key = "".join(ch for ch in os.getenv("TOOBIT_LIVE_API_KEY", "") if ch not in " \t\r\n\v\f")
    api_secret = "".join(ch for ch in os.getenv("TOOBIT_LIVE_API_SECRET", "") if ch not in " \t\r\n\v\f")
    if (
        not api_key or not api_secret or not api_key.isascii()
        or not all(33 <= ord(ch) <= 126 for ch in api_key)
        or not api_secret.isascii()
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in api_secret)
    ):
        raise HTTPException(status_code=503, detail="Toobit API credentials are not configured correctly")

    client = ToobitV2OrderClient(api_key, api_secret)
    try:
        # Use the same authenticated transport/signing implementation as the
        # live adapter. This avoids a second, drifting implementation of
        # Toobit's signed USER_DATA query format.
        payload = await _cached_open_tpsl_payload(client, api_key, api_secret)
        orders = [
            order for order in payload["data"]
            if str(order.get("symbol", "")).upper() == normalized
        ]
    except ToobitV2OrderError as exc:
        # Keep the response generic; the transport logs only sanitized
        # endpoint/code/message details and never credentials or signatures.
        logger.warning("Toobit TP/SL audit request failed reason=%s", str(exc)[:220])
        raise HTTPException(status_code=502, detail=f"Toobit TP/SL audit request failed: {str(exc)[:220]}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="Unexpected Toobit TP/SL response") from exc
    finally:
        await client.aclose()

    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return {
        "status": "connected",
        "mode": "READ_ONLY_TPSL_AUDIT",
        "source": (
            "Toobit V1 GET /api/v1/futures/openOrders"
            if payload.get("source") in {"V1_OPEN_ORDERS", "V1_OPEN_ORDERS_FALLBACK"}
            else "Toobit V2 GET /api/v2/futures/open-algo-orders"
        ),
        "symbol": normalized,
        "stop_category": "STOP_PROFIT_LOSS",
        "effective_order_count": len(orders),
        "orders": orders,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "live_order_submission": False,
    }


@router.get("/api/private/toobit/verify-stop/{symbol}")
async def verify_toobit_effective_stop_readonly(
    symbol: str,
    response: Response,
    position_side: str = Query(..., pattern=r"^(LONG|SHORT)$"),
    close_side: str = Query(..., pattern=r"^(BUY|SELL)$"),
    quantity: str = Query(..., min_length=1, max_length=40),
    stop_price: str = Query(..., min_length=1, max_length=40),
    trigger_by: str = Query(..., pattern=r"^(MARK_PRICE|CONTRACT_PRICE)$"),
    authorization: str | None = Header(default=None),
):
    """Verify one exact active attached stop against Toobit; signed read-only only."""
    normalized = str(symbol or "").strip().upper()
    if not SYMBOL_RE.fullmatch(normalized):
        raise HTTPException(status_code=400, detail="Invalid Toobit USDT-M futures symbol")

    internal_token = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
    if not internal_token_is_configured(internal_token):
        raise HTTPException(status_code=503, detail="Private Toobit audit is not configured")
    if not valid_internal_bearer(internal_token, authorization):
        raise HTTPException(status_code=401, detail="Unauthorized")

    api_key = "".join(ch for ch in os.getenv("TOOBIT_LIVE_API_KEY", "") if ch not in " \t\r\n\v\f")
    api_secret = "".join(ch for ch in os.getenv("TOOBIT_LIVE_API_SECRET", "") if ch not in " \t\r\n\v\f")
    if (
        not api_key or not api_secret or not api_key.isascii()
        or not all(33 <= ord(ch) <= 126 for ch in api_key)
        or not api_secret.isascii()
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in api_secret)
    ):
        raise HTTPException(status_code=503, detail="Toobit API credentials are not configured correctly")

    client = ToobitV2OrderClient(api_key, api_secret)
    try:
        verified = await verify_effective_stop_loss_from_exchange(
            client,
            symbol=normalized,
            position_side=position_side,
            close_side=close_side,
            quantity=quantity,
            stop_price=stop_price,
            trigger_by=trigger_by,
        )
    except ProtectionVerificationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ToobitV2OrderError as exc:
        logger.warning("Toobit effective stop verification failed reason=%s", str(exc)[:160])
        raise HTTPException(status_code=502, detail="Unable to verify effective Toobit stop-loss") from exc
    finally:
        await client.aclose()

    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    exchange_source = verified.pop("source", "V2_OPEN_ALGO_ORDERS")
    return {
        "status": "verified",
        "mode": "READ_ONLY_EFFECTIVE_STOP_VERIFICATION",
        "source": (
            "Toobit V1 GET /api/v1/futures/openOrders"
            if exchange_source in {"V1_OPEN_ORDERS", "V1_OPEN_ORDERS_FALLBACK"}
            else "Toobit V2 signed GET /api/v2/futures/open-algo-orders"
        ),
        **verified,
        "live_order_submission": False,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }



@router.get("/api/private/toobit/verify-take-profit/{symbol}")
async def verify_toobit_effective_take_profit_readonly(
    symbol: str,
    response: Response,
    position_side: str = Query(..., pattern=r"^(LONG|SHORT)$"),
    close_side: str = Query(..., pattern=r"^(BUY|SELL)$"),
    quantity: str = Query(..., min_length=1, max_length=40),
    take_profit_price: str = Query(..., min_length=1, max_length=40),
    trigger_by: str = Query(..., pattern=r"^(MARK_PRICE|CONTRACT_PRICE)$"),
    authorization: str | None = Header(default=None),
):
    """Verify one exact active take-profit against Toobit; signed read-only only."""
    normalized = str(symbol or "").strip().upper()
    if not SYMBOL_RE.fullmatch(normalized):
        raise HTTPException(status_code=400, detail="Invalid Toobit USDT-M futures symbol")

    internal_token = os.getenv("SAMER_INTERNAL_API_TOKEN", "")
    if not internal_token_is_configured(internal_token):
        raise HTTPException(status_code=503, detail="Private Toobit audit is not configured")
    if not valid_internal_bearer(internal_token, authorization):
        raise HTTPException(status_code=401, detail="Unauthorized")

    api_key = "".join(ch for ch in os.getenv("TOOBIT_LIVE_API_KEY", "") if ch not in " \t\r\n\v\f")
    api_secret = "".join(ch for ch in os.getenv("TOOBIT_LIVE_API_SECRET", "") if ch not in " \t\r\n\v\f")
    if (
        not api_key or not api_secret or not api_key.isascii()
        or not all(33 <= ord(ch) <= 126 for ch in api_key)
        or not api_secret.isascii()
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in api_secret)
    ):
        raise HTTPException(status_code=503, detail="Toobit API credentials are not configured correctly")

    client = ToobitV2OrderClient(api_key, api_secret)
    try:
        verified = await verify_effective_take_profit_from_exchange(
            client,
            symbol=normalized,
            position_side=position_side,
            close_side=close_side,
            quantity=quantity,
            take_profit_price=take_profit_price,
            trigger_by=trigger_by,
        )
    except ProtectionVerificationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ToobitV2OrderError as exc:
        logger.warning("Toobit effective take-profit verification failed reason=%s", str(exc)[:160])
        raise HTTPException(status_code=502, detail="Unable to verify effective Toobit take-profit") from exc
    finally:
        await client.aclose()

    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    exchange_source = verified.pop("source", "V2_OPEN_ALGO_ORDERS")
    return {
        "status": "verified",
        "mode": "READ_ONLY_EFFECTIVE_TAKE_PROFIT_VERIFICATION",
        "source": (
            "Toobit V1 GET /api/v1/futures/openOrders"
            if exchange_source == "V1_OPEN_ORDERS_FALLBACK"
            else "Toobit V2 signed GET /api/v2/futures/open-algo-orders"
        ),
        **verified,
        "live_order_submission": False,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


# Live order lifecycle routes share the private Toobit API namespace.
from app.toobit_live_adapter import router as toobit_live_order_router
router.include_router(toobit_live_order_router)
