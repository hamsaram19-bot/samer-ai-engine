"""Independent Toobit Spot API adapter.

Live order submission is deliberately absent in this release. Supports public
metadata, authenticated account reads, and Toobit's non-executing orderTest.
"""
from __future__ import annotations

import asyncio

import hashlib
import hmac
import os
import re
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any, Mapping
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Header, HTTPException
from app.toobit_spot_ledger import SQLiteSpotOrderLedger
from app.toobit_spot_reconciliation import reconcile_exact_order, SpotReconciliationError
from app.toobit_spot_position_risk import SQLiteSpotPositionRisk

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


def _decimal(value: Any, field: str, *, allow_zero: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise SpotAdapterError(f"invalid_{field}") from None
    if not result.is_finite() or (result < 0 if allow_zero else result <= 0):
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


def _spot_ledger() -> SQLiteSpotOrderLedger:
    path = os.getenv("SAMER_SQLITE_PATH", "").strip()
    if not path:
        raise SpotAdapterError("spot_persistent_database_path_unconfigured")
    return SQLiteSpotOrderLedger(path)


def _local_created_ms(value: str) -> int:
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError()
        return int(stamp.timestamp() * 1000)
    except (ValueError, TypeError, AttributeError):
        raise SpotAdapterError("invalid_local_order_created_at") from None


@router.get("/api/private/toobit/spot/order")
async def spot_query_order(client_order_id: str, authorization: str | None = Header(default=None)):
    _authorize(authorization)
    if not client_order_id or len(client_order_id) > 64:
        raise HTTPException(status_code=422, detail="invalid_client_order_id")
    try:
        return await _request("GET", "/api/v1/spot/order",
                              {"origClientOrderId": client_order_id}, signed=True)
    except SpotAdapterError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


async def _fetch_spot_trades_paginated(symbol: str, start_time: int | None = None,
                                     end_time: int | None = None, *,
                                     page_limit: int = 1000, max_pages: int = 10) -> dict[str, Any]:
    if not 1 <= page_limit <= 1000 or not 1 <= max_pages <= 20:
        raise SpotAdapterError("invalid_trade_pagination_bounds")
    rows_by_id: dict[str, dict[str, Any]] = {}
    from_id: str | None = None
    complete = False
    pages = 0
    for _ in range(max_pages):
        params = {"symbol": symbol, "startTime": start_time, "endTime": end_time,
                  "limit": page_limit, "fromId": from_id}
        page = await _request("GET", "/api/v1/account/trades", params, signed=True)
        if not isinstance(page, list):
            raise SpotAdapterError("invalid_spot_trade_list_response")
        pages += 1
        if not page:
            complete = True
            break
        numeric_ids: list[int] = []
        for row in page:
            if not isinstance(row, dict):
                raise SpotAdapterError("invalid_spot_trade_row")
            trade_id = str(row.get("id", ""))
            if not trade_id or not trade_id.isdigit():
                raise SpotAdapterError("spot_trade_id_not_paginatable")
            numeric_ids.append(int(trade_id))
            previous = rows_by_id.get(trade_id)
            if previous is not None and previous != row:
                raise SpotAdapterError("spot_trade_id_conflicting_duplicate")
            rows_by_id[trade_id] = row
        if len(page) < page_limit:
            complete = True
            break
        next_cursor = str(min(numeric_ids))
        if from_id is not None and int(next_cursor) >= int(from_id):
            raise SpotAdapterError("spot_trade_pagination_cursor_did_not_advance")
        from_id = next_cursor
    return {"symbol": symbol, "rows": list(rows_by_id.values()), "page_count": pages,
            "page_limit": page_limit, "pagination_complete": complete,
            "possibly_truncated": not complete}


@router.get("/api/private/toobit/spot/trades")
async def spot_account_trades(symbol: str, start_time: int | None = None,
                              end_time: int | None = None,
                              authorization: str | None = Header(default=None)):
    _authorize(authorization)
    symbol = symbol.upper()
    if not _SYMBOL.fullmatch(symbol):
        raise HTTPException(status_code=422, detail="invalid_spot_symbol")
    if ((start_time is not None and start_time <= 0)
            or (end_time is not None and end_time <= 0)
            or (start_time is not None and end_time is not None and start_time > end_time)):
        raise HTTPException(status_code=422, detail="invalid_trade_time_range")
    try:
        return await _fetch_spot_trades_paginated(symbol, start_time, end_time)
    except SpotAdapterError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@router.post("/api/private/toobit/spot/reconcile/{idempotency_key}")
async def spot_reconcile_order(
    idempotency_key: str,
    managed_position_id: str | None = None,
    base_asset: str | None = None,
    quote_asset: str | None = None,
    stop_loss_price: str | None = None,
    take_profit_price: str | None = None,
    authorization: str | None = Header(default=None),
):
    _authorize(authorization)
    if not idempotency_key or len(idempotency_key) > 128:
        raise HTTPException(status_code=422, detail="invalid_idempotency_key")
    try:
        ledger = _spot_ledger()
        local = ledger.get_order(idempotency_key)
        if local is None:
            raise HTTPException(status_code=404, detail="spot_order_intent_not_found")
        order = await _request("GET", "/api/v1/spot/order",
            {"origClientOrderId": local.client_order_id}, signed=True)
        if not isinstance(order, dict):
            raise SpotAdapterError("invalid_spot_order_response")
        start_ms = _local_created_ms(local.created_at)
        trade_history = await _fetch_spot_trades_paginated(
            local.symbol, start_ms, int(time.time() * 1000), page_limit=1000, max_pages=10
        )
        managed_requested = any(value is not None for value in (
            managed_position_id, base_asset, quote_asset, stop_loss_price, take_profit_price
        ))
        if managed_requested and not all((managed_position_id, base_asset, quote_asset)):
            raise HTTPException(status_code=422, detail="managed_spot_position_identity_and_assets_required")
        if managed_requested and local.side == "BUY" and not all((stop_loss_price, take_profit_price)):
            raise HTTPException(status_code=422, detail="managed_spot_protection_prices_required")
        position_risk = SQLiteSpotPositionRisk(os.getenv("SAMER_SQLITE_PATH", "").strip()) if managed_requested else None
        result = reconcile_exact_order(
            ledger, idempotency_key, order, trade_history["rows"],
            managed_position_risk=position_risk,
            managed_position_id=managed_position_id,
            base_asset=base_asset, quote_asset=quote_asset,
            stop_loss_price=stop_loss_price, take_profit_price=take_profit_price,
        )
        result["trade_page_count"] = trade_history["page_count"]
        result["trade_pagination_complete"] = trade_history["pagination_complete"]
        if not trade_history["pagination_complete"]:
            result["fills_complete"] = False
        return result
    except HTTPException:
        raise
    except (SpotAdapterError, SpotReconciliationError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


def normalize_spot_market_snapshot(*, symbol: str, server_time: Any, klines: Any,
                                   depth: Any, trades: Any, now_ms: int | None = None) -> dict[str, Any]:
    """Normalize Toobit public 15m candles, depth and trades; reject stale inputs."""
    symbol = str(symbol).upper()
    if not _SYMBOL.fullmatch(symbol):
        raise SpotAdapterError("invalid_spot_symbol")
    try:
        exchange_ms = int(server_time.get("serverTime")) if isinstance(server_time, dict) else 0
    except (TypeError, ValueError):
        exchange_ms = 0
    if exchange_ms <= 0:
        raise SpotAdapterError("spot_server_time_unavailable")
    current_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    if abs(current_ms - exchange_ms) > 30_000:
        raise SpotAdapterError("spot_server_time_skew")
    if not isinstance(klines, list) or not isinstance(depth, dict) or not isinstance(trades, list):
        raise SpotAdapterError("invalid_spot_market_data_response")
    normalized_candles = []
    for row in klines:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            raise SpotAdapterError("invalid_spot_kline_row")
        try:
            open_ms = int(row[0])
            values = [_decimal(row[i], "kline_price") for i in (1, 2, 3, 4)]
            volume = _decimal(row[5], "kline_volume", allow_zero=True)
        except (TypeError, ValueError):
            raise SpotAdapterError("invalid_spot_kline_row") from None
        if open_ms + 900_000 <= exchange_ms:
            normalized_candles.append({
                "time": open_ms, "open": float(values[0]), "high": float(values[1]),
                "low": float(values[2]), "close": float(values[3]), "volume": float(volume),
            })
    normalized_candles.sort(key=lambda item: item["time"])
    if len(normalized_candles) < 60:
        raise SpotAdapterError("insufficient_closed_spot_15m_candles")
    if normalized_candles[-1]["time"] + 900_000 > exchange_ms:
        raise SpotAdapterError("last_spot_candle_not_closed")

    try:
        depth_time = int(depth.get("t"))
        bids = depth.get("b", [])
        asks = depth.get("a", [])
    except (TypeError, ValueError):
        raise SpotAdapterError("invalid_spot_orderbook") from None
    if depth_time <= 0 or exchange_ms - depth_time > 30_000 or depth_time > exchange_ms + 5_000:
        raise SpotAdapterError("stale_spot_orderbook")
    if not isinstance(bids, list) or not isinstance(asks, list):
        raise SpotAdapterError("invalid_spot_orderbook")
    bid_quote = Decimal(0)
    ask_quote = Decimal(0)
    for row in bids[:20]:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            raise SpotAdapterError("invalid_spot_bid_level")
        bid_quote += _decimal(row[0], "bid_price") * _decimal(row[1], "bid_quantity")
    for row in asks[:20]:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            raise SpotAdapterError("invalid_spot_ask_level")
        ask_quote += _decimal(row[0], "ask_price") * _decimal(row[1], "ask_quantity")
    if bid_quote + ask_quote <= 0:
        book_imbalance = None
    else:
        book_imbalance = float((bid_quote - ask_quote) / (bid_quote + ask_quote))

    trade_quote_buy = Decimal(0)
    trade_quote_sell = Decimal(0)
    latest_trade_ms = 0
    for row in trades:
        if not isinstance(row, dict):
            raise SpotAdapterError("invalid_spot_trade_row")
        try:
            trade_ms = int(row.get("t"))
        except (TypeError, ValueError):
            raise SpotAdapterError("invalid_spot_trade_timestamp") from None
        latest_trade_ms = max(latest_trade_ms, trade_ms)
        quote_value = _decimal(row.get("p"), "trade_price") * _decimal(row.get("q"), "trade_quantity")
        buyer_maker = row.get("ibm")
        if buyer_maker is True or str(buyer_maker).lower() == "true":
            trade_quote_sell += quote_value
        elif buyer_maker is False or str(buyer_maker).lower() == "false":
            trade_quote_buy += quote_value
        else:
            raise SpotAdapterError("invalid_spot_trade_direction")
    if trades and (latest_trade_ms <= 0 or exchange_ms - latest_trade_ms > 60_000
                   or latest_trade_ms > exchange_ms + 5_000):
        raise SpotAdapterError("stale_spot_trade_flow")
    total_flow = trade_quote_buy + trade_quote_sell
    flow_imbalance = (float((trade_quote_buy - trade_quote_sell) / total_flow)
                      if total_flow > 0 else None)

    if not bids or not asks:
        raise SpotAdapterError("spot_best_bid_ask_unavailable")
    best_bid = _decimal(bids[0][0], "best_bid")
    best_ask = _decimal(asks[0][0], "best_ask")
    if best_ask <= best_bid:
        raise SpotAdapterError("crossed_or_invalid_spot_orderbook")
    mid = (best_bid + best_ask) / Decimal(2)
    spread_bps = (best_ask - best_bid) / mid * Decimal(10_000)
    return {
        "mode": "SPOT_READ_ONLY_MARKET_SNAPSHOT", "symbol": symbol,
        "exchange_time_ms": exchange_ms, "received_time_ms": current_ms,
        "candles_interval": "15m", "closed_candle_count": len(normalized_candles),
        "candles": normalized_candles[-120:],
        "orderbook_imbalance": book_imbalance, "trade_flow_imbalance": flow_imbalance,
        "spread_bps": str(spread_bps), "best_bid": str(best_bid), "best_ask": str(best_ask),
        "orderbook_time_ms": depth_time, "latest_trade_time_ms": latest_trade_ms or None,
        "exchange_order_submitted": False,
    }


@router.get("/api/private/toobit/spot/market-snapshot")
async def spot_market_snapshot(symbol: str, authorization: str | None = Header(default=None)):
    _authorize(authorization)
    symbol = symbol.upper()
    if not _SYMBOL.fullmatch(symbol):
        raise HTTPException(status_code=422, detail="invalid_spot_symbol")
    try:
        server_time, klines, depth, trades = await asyncio.gather(
            _request("GET", "/api/v1/time"),
            _request("GET", "/quote/v1/klines", {"symbol": symbol, "interval": "15m", "limit": 120}),
            _request("GET", "/quote/v1/depth", {"symbol": symbol, "limit": 20}),
            _request("GET", "/quote/v1/trades", {"symbol": symbol, "limit": 60}),
        )
        return normalize_spot_market_snapshot(
            symbol=symbol, server_time=server_time, klines=klines,
            depth=depth, trades=trades,
        )
    except SpotAdapterError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
