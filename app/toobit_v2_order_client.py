"""Authenticated Toobit Futures transport used by the live order adapter.

V2 is used for supported order mutations; V1 openOrders is used to read TP/SL

Mutating methods require explicit constructor opt-in and never retry because a
timed-out write can leave exchange state ambiguous. Production calls are made
only by the adapter after account sizing, leverage, risk, and kill-switch checks.
"""
from __future__ import annotations

import asyncio
import hashlib
from decimal import Decimal, InvalidOperation
import hmac
import json
import re
import time
from typing import Any, Mapping
from urllib.parse import urlencode

import httpx


BASE_URL = "https://api.toobit.com"
ORDER_PATH = "/api/v2/futures/order"
OPEN_ORDERS_PATH = "/api/v2/futures/open-orders"
DEFAULT_RECV_WINDOW = 5000


class ToobitV2OrderError(RuntimeError):
    """Sanitized transport, authentication, or exchange response error."""


class LiveMutationDisabled(ToobitV2OrderError):
    """Raised when an exchange mutation has not been explicitly enabled."""


def _safe_text(value: Any, limit: int = 180) -> str:
    return re.sub(r"[\r\n\t]+", " ", str(value or ""))[:limit]


def _normalize_v1_tpsl_order(row: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize V1 STOP_PROFIT_LOSS rows to the internal protection schema."""
    order_type = str(row.get("orderType", "")).upper()
    if order_type.startswith("STOP_LONG_"):
        expected_position_side = "LONG"
    elif order_type.startswith("STOP_SHORT_"):
        expected_position_side = "SHORT"
    else:
        raise ToobitV2OrderError("unexpected_v1_tpsl_order_type")
    if order_type.endswith("_LOSS"):
        expected_stop_order_type = "STOP_LOSS"
    elif order_type.endswith("_PROFIT"):
        expected_stop_order_type = "TAKE_PROFIT"
    else:
        raise ToobitV2OrderError("unexpected_v1_tpsl_order_type")

    position_side = str(row.get("positionSide") or expected_position_side).upper()
    if position_side != expected_position_side:
        raise ToobitV2OrderError("inconsistent_v1_tpsl_position_side")
    raw_side = str(row.get("side", "")).upper()
    side = {"SELL_CLOSE": "SELL", "BUY_CLOSE": "BUY"}.get(raw_side, raw_side)
    expected_close_side = "SELL" if position_side == "LONG" else "BUY"
    if side != expected_close_side:
        raise ToobitV2OrderError("inconsistent_v1_tpsl_close_side")

    raw_stop_type = str(row.get("stopType") or "").upper()
    if raw_stop_type:
        if raw_stop_type not in {"FIXED_STOP", "TRAILING_STOP"}:
            raise ToobitV2OrderError("unexpected_v1_tpsl_stop_type")
        stop_type = raw_stop_type
    else:
        try:
            trailing = (
                str(row.get("triggerType", "0")) == "1"
                or Decimal(str(row.get("activePrice", "0") or "0")) > 0
                or Decimal(str(row.get("fallQuantity", "0") or "0")) > 0
            )
        except (InvalidOperation, ValueError):
            raise ToobitV2OrderError("invalid_v1_tpsl_trailing_fields") from None
        stop_type = "TRAILING_STOP" if trailing else "FIXED_STOP"

    normalized = dict(row)
    normalized.update({
        "positionSide": position_side,
        "side": side,
        "stopOrderType": expected_stop_order_type,
        "stopType": stop_type,
        "triggerBy": str(row.get("triggerBy") or "CONTRACT_PRICE").upper(),
    })
    return normalized


class ToobitV2OrderClient:
    """Authenticated Toobit order client; mutations are disabled by default.

    http_client is injectable for deterministic tests. Production mutation
    opt-in is confined to the authenticated live adapter.
    """

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        *,
        http_client: httpx.AsyncClient | None = None,
        mutations_enabled: bool = False,
        recv_window: int = DEFAULT_RECV_WINDOW,
        timeout: float = 8.0,
    ) -> None:
        if not api_key or not api_secret:
            raise ValueError("toobit_credentials_required")
        if not api_key.isascii() or not api_secret.isascii():
            raise ValueError("toobit_credentials_must_be_ascii")
        if any(ord(ch) < 33 or ord(ch) > 126 for ch in api_key):
            raise ValueError("invalid_api_key_header")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in api_secret):
            raise ValueError("invalid_api_secret")
        if isinstance(recv_window, bool) or not 1000 <= int(recv_window) <= 60000:
            raise ValueError("invalid_recv_window")
        self._api_key = api_key
        self._api_secret = api_secret.encode("utf-8")
        self._mutations_enabled = bool(mutations_enabled)
        self._recv_window = int(recv_window)
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            base_url=BASE_URL,
            timeout=httpx.Timeout(timeout, connect=min(timeout, 4.0)),
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    def _signed_query(
        self,
        params: Mapping[str, Any] | None = None,
        *,
        include_recv_window: bool = True,
    ) -> str:
        values = dict(params or {})
        values["timestamp"] = int(time.time() * 1000)
        if include_recv_window:
            values["recvWindow"] = self._recv_window
        query = urlencode(values)
        signature = hmac.new(
            self._api_secret, query.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return f"{query}&signature={signature}"

    def _signed_json_body_query(
        self, params: Mapping[str, Any], raw_body: bytes
    ) -> str:
        """Sign V2 JSON POSTs as queryString + exact raw JSON body bytes."""
        values = dict(params)
        values["timestamp"] = int(time.time() * 1000)
        values["recvWindow"] = self._recv_window
        query = urlencode(values)
        signature = hmac.new(
            self._api_secret, query.encode("utf-8") + raw_body,
            hashlib.sha256,
        ).hexdigest()
        return f"{query}&signature={signature}"

    def _headers(self) -> dict[str, str]:
        return {"X-BB-APIKEY": self._api_key, "Content-Type": "application/json"}


    async def _readonly_get_with_retry(
        self, path: str, params: Mapping[str, Any], *, operation: str,
        max_attempts: int = 3,
    ) -> httpx.Response:
        """Retry only idempotent authenticated GETs on transport/5xx/429 failures."""
        last_transport: httpx.RequestError | None = None
        response: httpx.Response | None = None
        for attempt in range(max_attempts):
            query = self._signed_query(params)
            try:
                response = await self._http.get(
                    f"{path}?{query}", headers=self._headers(),
                )
                retryable_status = response.status_code >= 500 or response.status_code == 429
                if not retryable_status or attempt + 1 >= max_attempts:
                    return response
                if response.status_code == 429:
                    try:
                        retry_after = float(response.headers.get("Retry-After", "0.5"))
                    except (TypeError, ValueError):
                        retry_after = 0.5 * (attempt + 1)
                    retry_delay = min(5.0, max(0.15, retry_after))
                else:
                    retry_delay = 0.15 * (attempt + 1)
            except httpx.RequestError as exc:
                last_transport = exc
                if attempt + 1 >= max_attempts:
                    raise ToobitV2OrderError(
                        f"{operation}_transport:{type(exc).__name__}:attempts_exhausted"
                    ) from None
                retry_delay = 0.15 * (attempt + 1)
            await asyncio.sleep(retry_delay)
        if response is not None:
            return response
        raise ToobitV2OrderError(
            f"{operation}_transport:{type(last_transport).__name__ if last_transport else 'unknown'}"
        )

    @staticmethod
    def _decode(response: httpx.Response) -> dict[str, Any]:
        if response.is_error:
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            code = payload.get("code") if isinstance(payload, dict) else None
            message = payload.get("msg") if isinstance(payload, dict) else None
            # Include only the HTTP method and path to identify which
            # exchange operation rejected the request. Never log query strings,
            # signatures, request bodies, API keys, or account values.
            request = response.request
            endpoint = f"{request.method} {request.url.path}" if request else "UNKNOWN"
            raise ToobitV2OrderError(
                f"toobit_http_{response.status_code}:{endpoint}:"
                f"{_safe_text(code)}:{_safe_text(message)}"
            )
        try:
            payload = response.json()
        except ValueError:
            raise ToobitV2OrderError("toobit_invalid_json_response") from None
        if not isinstance(payload, dict):
            raise ToobitV2OrderError("toobit_unexpected_response_shape")
        if payload.get("code") not in (None, 0, "0", "SUCCESS", 200, "200"):
            raise ToobitV2OrderError(
                f"toobit_rejected_request:{_safe_text(payload.get('code'))}:"
                f"{_safe_text(payload.get('msg'))}"
            )
        return payload

    async def get_order(
        self, *, symbol: str, orig_client_order_id: str,
        exchange_order_id: str | None = None,
    ) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", str(symbol).upper()):
            raise ValueError("invalid_futures_symbol")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", str(orig_client_order_id)):
            raise ValueError("invalid_client_order_id")
        # Prefer the durable exchange order ID when the ledger has one. Toobit
        # supports either orderId or origClientOrderId; the ID path avoids
        # ambiguity in client-ID lookups while preserving the same identity
        # checks in the caller after the read.
        normalized_exchange_id = str(exchange_order_id or "").strip()
        if normalized_exchange_id and not re.fullmatch(r"[0-9]{1,32}", normalized_exchange_id):
            raise ValueError("invalid_exchange_order_id")
        lookup_identity = (
            {"orderId": normalized_exchange_id}
            if normalized_exchange_id
            else {"origClientOrderId": str(orig_client_order_id)}
        )
        query = self._signed_query({
            **lookup_identity,
            "category": "USDT",
        })
        v2_error: ToobitV2OrderError | None = None
        try:
            response = await self._http.get(
                f"{ORDER_PATH}?{query}", headers=self._headers()
            )
            payload = self._decode(response)
            data = payload.get("data")
            if isinstance(data, dict) and data:
                return payload
            v2_error = ToobitV2OrderError("toobit_v2_order_lookup_empty")
        except httpx.RequestError as exc:
            v2_error = ToobitV2OrderError(
                f"toobit_v2_order_lookup_transport:{type(exc).__name__}"
            )
        except ToobitV2OrderError as exc:
            v2_error = exc

        # Compatibility fallback: the documented V1 single-order USER_DATA
        # endpoint accepts the same origClientOrderId and returns the regular
        # order fields needed for reconciliation. This is read-only and is
        # attempted only when the V2 lookup fails or returns no order.
        # Do not constrain single-order lookup to LIMIT: entry orders may be
        # MARKET or another supported type, and the optional V1 type filter
        # would incorrectly hide those orders during reconciliation.
        v1_query = self._signed_query({
            **lookup_identity,
            "category": "USDT",
        })
        try:
            response = await self._http.get(
                f"/api/v1/futures/order?{v1_query}", headers=self._headers()
            )
        except httpx.RequestError as exc:
            raise ToobitV2OrderError(
                f"toobit_order_lookup_failed:v2={v2_error};v1_transport={type(exc).__name__}"
            ) from None
        try:
            return self._decode(response)
        except ToobitV2OrderError as exc:
            v1_error = exc

        # A stale exchange order ID can be absent even while the order remains
        # addressable by the caller-generated client ID. Retry by client ID
        # only for documented invalid-ID/not-found responses; never turn an
        # authentication, transport, or server failure into a second lookup.
        lookup_miss_codes = (":-1130:", ":-2013:")
        v2_is_lookup_miss = (
            v2_error is not None
            and any(code in str(v2_error) for code in lookup_miss_codes)
        ) or str(v2_error) == "toobit_v2_order_lookup_empty"
        v1_is_lookup_miss = any(
            code in str(v1_error) for code in lookup_miss_codes
        )
        if normalized_exchange_id and v2_is_lookup_miss and v1_is_lookup_miss:
            client_identity = {"origClientOrderId": str(orig_client_order_id)}
            client_v2_error: ToobitV2OrderError | None = None
            client_v2_query = self._signed_query({
                **client_identity, "category": "USDT",
            })
            try:
                response = await self._http.get(
                    f"{ORDER_PATH}?{client_v2_query}", headers=self._headers()
                )
                payload = self._decode(response)
                data = payload.get("data")
                if isinstance(data, dict) and data:
                    return payload
                client_v2_error = ToobitV2OrderError(
                    "toobit_v2_client_id_lookup_empty"
                )
            except httpx.RequestError as retry_exc:
                raise ToobitV2OrderError(
                    "toobit_client_id_lookup_transport:"
                    f"{type(retry_exc).__name__}"
                ) from None
            except ToobitV2OrderError as retry_exc:
                client_v2_error = retry_exc

            # V1 remains a read-only compatibility path for client-ID lookup.
            # Keep the client-ID fallback type-agnostic for MARKET entries.
            client_v1_query = self._signed_query({
                **client_identity, "category": "USDT",
            })
            try:
                response = await self._http.get(
                    f"/api/v1/futures/order?{client_v1_query}",
                    headers=self._headers(),
                )
                return self._decode(response)
            except httpx.RequestError as retry_exc:
                raise ToobitV2OrderError(
                    "toobit_client_id_lookup_v1_transport:"
                    f"{type(retry_exc).__name__}"
                ) from None
            except ToobitV2OrderError as retry_exc:
                raise ToobitV2OrderError(
                    f"toobit_order_lookup_failed:exchange_id_v2={v2_error};"
                    f"exchange_id_v1={v1_error};client_id_v2={client_v2_error};"
                    f"client_id_v1={retry_exc}"
                ) from None

        raise ToobitV2OrderError(
            f"toobit_order_lookup_failed:v2={v2_error};v1={v1_error}"
        ) from None

    async def list_history_orders(
        self, *, symbol: str, start_time_ms: int, end_time_ms: int,
        page_size: int = 1000, max_pages: int = 20,
    ) -> dict[str, Any]:
        """Read complete V1 historyOrders pages in a bounded time window.

        The documented no-cursor response may return only the latest order.
        Read that order as an anchor, then use its exclusive orderId cursor
        (anchor + 1) to retrieve the bounded descending page sequence.
        """
        normalized = str(symbol).upper()
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized):
            raise ValueError("invalid_futures_symbol")
        if isinstance(start_time_ms, bool) or int(start_time_ms) <= 0:
            raise ValueError("invalid_history_order_start_time")
        if isinstance(end_time_ms, bool) or int(end_time_ms) < int(start_time_ms):
            raise ValueError("invalid_history_order_end_time")
        if isinstance(page_size, bool) or not 1 <= int(page_size) <= 1000:
            raise ValueError("invalid_history_order_page_size")
        if isinstance(max_pages, bool) or not 1 <= int(max_pages) <= 100:
            raise ValueError("invalid_history_order_max_pages")

        async def fetch_page(*, cursor: str | None, limit: int) -> list[dict[str, Any]]:
            params: dict[str, Any] = {
                "symbol": normalized, "startTime": int(start_time_ms),
                "endTime": int(end_time_ms), "limit": int(limit),
                "category": "USDT",
            }
            if cursor is not None:
                params["orderId"] = cursor
            query = self._signed_query(params)
            try:
                response = await self._http.get(
                    f"/api/v1/futures/historyOrders?{query}", headers=self._headers()
                )
            except httpx.RequestError as exc:
                raise ToobitV2OrderError(
                    f"toobit_history_orders_transport:{type(exc).__name__}"
                ) from None
            if response.is_error:
                self._decode(response)
            try:
                payload = response.json()
            except ValueError:
                raise ToobitV2OrderError("toobit_history_orders_invalid_json") from None
            if isinstance(payload, dict):
                if payload.get("code") not in (None, 0, "0", "SUCCESS", 200, "200"):
                    raise ToobitV2OrderError(
                        f"toobit_history_orders_rejected:{_safe_text(payload.get('code'))}:"
                        f"{_safe_text(payload.get('msg'))}"
                    )
                page = payload.get("data")
            else:
                page = payload
            if (
                not isinstance(page, list)
                or len(page) > limit
                or any(not isinstance(item, dict) for item in page)
            ):
                raise ToobitV2OrderError("toobit_history_orders_unexpected_shape")
            return page

        def validate_order(row: dict[str, Any], *, cursor: int | None = None) -> str:
            order_id = str(row.get("orderId") or "").strip()
            if not re.fullmatch(r"[0-9]{1,32}", order_id):
                raise ToobitV2OrderError("toobit_history_order_id_invalid")
            if str(row.get("symbol") or "").upper() != normalized:
                raise ToobitV2OrderError("toobit_history_order_symbol_mismatch")
            try:
                created_ms = int(str(row.get("time")))
            except (TypeError, ValueError):
                raise ToobitV2OrderError("toobit_history_order_time_invalid") from None
            if created_ms < int(start_time_ms) or created_ms > int(end_time_ms):
                raise ToobitV2OrderError("toobit_history_order_outside_requested_window")
            if cursor is not None and int(order_id) >= cursor:
                raise ToobitV2OrderError("toobit_history_order_cursor_not_exclusive")
            return order_id

        anchor_page = await fetch_page(cursor=None, limit=1)
        if not anchor_page:
            return {"code": 200, "data": [], "source": "V1_HISTORY_ORDERS_PAGED"}
        if len(anchor_page) != 1:
            raise ToobitV2OrderError("toobit_history_orders_anchor_shape_invalid")
        anchor = anchor_page[0]
        anchor_id = validate_order(anchor)
        anchor_numeric = int(anchor_id)
        if anchor_numeric >= 9_223_372_036_854_775_806:
            raise ToobitV2OrderError("toobit_history_orders_anchor_cursor_overflow")
        rows_by_id: dict[str, dict[str, Any]] = {anchor_id: anchor}
        cursor = str(anchor_numeric + 1)
        seen_cursors: set[str] = {cursor}

        anchor_duplicate_allowed = True
        for _ in range(int(max_pages)):
            page = await fetch_page(cursor=cursor, limit=int(page_size))
            numeric_ids: list[int] = []
            page_seen: set[str] = set()
            for item in page:
                order_id = validate_order(item, cursor=int(cursor))
                if order_id in page_seen:
                    raise ToobitV2OrderError("toobit_history_order_duplicate_id")
                page_seen.add(order_id)
                numeric_ids.append(int(order_id))
                previous = rows_by_id.get(order_id)
                if previous is not None:
                    if (
                        anchor_duplicate_allowed and order_id == anchor_id
                        and previous == item
                    ):
                        continue
                    if previous != item:
                        raise ToobitV2OrderError("toobit_history_order_conflicting_duplicate")
                    raise ToobitV2OrderError("toobit_history_order_duplicate_id")
                rows_by_id[order_id] = item
            anchor_duplicate_allowed = False
            if numeric_ids != sorted(numeric_ids, reverse=True):
                raise ToobitV2OrderError("toobit_history_order_page_order_invalid")
            if len(page) < int(page_size):
                rows = sorted(
                    rows_by_id.values(),
                    key=lambda item: int(str(item["orderId"])),
                    reverse=True,
                )
                return {"code": 200, "data": rows, "source": "V1_HISTORY_ORDERS_PAGED"}
            next_cursor = str(min(numeric_ids))
            if next_cursor in seen_cursors or next_cursor == cursor:
                raise ToobitV2OrderError("toobit_history_order_cursor_stalled")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise ToobitV2OrderError("toobit_history_order_page_limit_reached")

    async def _list_v2_history_pages(
        self, *, path: str, operation: str, params: dict[str, Any],
        page_size: int, max_pages: int,
    ) -> dict[str, Any]:
        rows_by_id: dict[str, dict[str, Any]] = {}
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(int(max_pages)):
            page_params = dict(params)
            if cursor is not None:
                page_params["orderId"] = cursor
            response = await self._readonly_get_with_retry(
                path, page_params, operation=operation,
            )
            payload = self._decode(response)
            page = payload.get("data")
            if not isinstance(page, list) or len(page) > int(page_size) or any(
                not isinstance(item, dict) for item in page
            ):
                raise ToobitV2OrderError(f"{operation}_unexpected_shape")
            numeric_ids: list[int] = []
            for item in page:
                order_id = str(item.get("orderId") or "").strip()
                symbol = str(item.get("symbol") or "").strip().upper()
                if not re.fullmatch(r"[0-9]{1,32}", order_id):
                    raise ToobitV2OrderError(f"{operation}_order_id_invalid")
                if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", symbol):
                    raise ToobitV2OrderError(f"{operation}_symbol_invalid")
                try:
                    created_ms = int(str(item.get("time")))
                except (TypeError, ValueError, OverflowError):
                    raise ToobitV2OrderError(f"{operation}_time_invalid") from None
                if created_ms < int(params["startTime"]) or created_ms > int(params["endTime"]):
                    raise ToobitV2OrderError(f"{operation}_outside_requested_window")
                numeric_id = int(order_id)
                if cursor is not None and numeric_id >= int(cursor):
                    raise ToobitV2OrderError(f"{operation}_cursor_not_exclusive")
                if order_id in rows_by_id:
                    raise ToobitV2OrderError(f"{operation}_duplicate_order_id")
                rows_by_id[order_id] = item
                numeric_ids.append(numeric_id)
            if numeric_ids != sorted(numeric_ids, reverse=True):
                raise ToobitV2OrderError(f"{operation}_page_order_invalid")
            if len(page) < int(page_size):
                rows = sorted(rows_by_id.values(), key=lambda item: int(str(item["orderId"])), reverse=True)
                return {"code": 200, "data": rows, "source": operation.upper() + "_PAGED"}
            if not numeric_ids:
                raise ToobitV2OrderError(f"{operation}_empty_full_page")
            next_cursor = str(min(numeric_ids))
            if next_cursor in seen_cursors or next_cursor == cursor:
                raise ToobitV2OrderError(f"{operation}_cursor_stalled")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise ToobitV2OrderError(f"{operation}_page_limit_reached")

    async def list_history_tpsl_orders_v1_all(
        self, *, start_time_ms: int, end_time_ms: int,
        page_size: int = 1000, max_pages: int = 20,
    ) -> dict[str, Any]:
        """Read V1 STOP/TP-SL history account-wide, preserving executedOrderId."""
        if isinstance(start_time_ms, bool) or int(start_time_ms) <= 0:
            raise ValueError("invalid_tpsl_history_start_time")
        if isinstance(end_time_ms, bool) or int(end_time_ms) < int(start_time_ms):
            raise ValueError("invalid_tpsl_history_end_time")
        if int(end_time_ms) - int(start_time_ms) > 90 * 24 * 60 * 60 * 1000:
            raise ValueError("tpsl_history_window_exceeds_90_days")
        if isinstance(page_size, bool) or not 1 <= int(page_size) <= 1000:
            raise ValueError("invalid_tpsl_history_page_size")
        if isinstance(max_pages, bool) or not 1 <= int(max_pages) <= 100:
            raise ValueError("invalid_tpsl_history_max_pages")
        base_params: dict[str, Any] = {
            "type": "STOP", "category": "USDT",
            "startTime": int(start_time_ms), "endTime": int(end_time_ms),
            "limit": int(page_size),
        }
        rows_by_id: dict[str, dict[str, Any]] = {}
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(int(max_pages)):
            params = dict(base_params)
            if cursor is not None:
                params["orderId"] = cursor
            response = await self._readonly_get_with_retry(
                "/api/v1/futures/historyOrders", params,
                operation="toobit_history_tpsl_orders_v1",
            )
            if response.is_error:
                self._decode(response)
            try:
                payload = response.json()
            except ValueError:
                raise ToobitV2OrderError("toobit_history_tpsl_orders_v1_invalid_json") from None
            if isinstance(payload, dict):
                if payload.get("code") not in (None, 0, "0", "SUCCESS", 200, "200"):
                    raise ToobitV2OrderError("toobit_history_tpsl_orders_v1_rejected")
                page = payload.get("data")
            else:
                page = payload
            if not isinstance(page, list) or len(page) > int(page_size) or any(
                not isinstance(item, dict) for item in page
            ):
                raise ToobitV2OrderError("toobit_history_tpsl_orders_v1_unexpected_shape")
            numeric_ids: list[int] = []
            for item in page:
                order_id = str(item.get("orderId") or "").strip()
                symbol = str(item.get("symbol") or "").strip().upper()
                if not re.fullmatch(r"[0-9]{1,32}", order_id):
                    raise ToobitV2OrderError("toobit_history_tpsl_order_id_invalid")
                if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", symbol):
                    raise ToobitV2OrderError("toobit_history_tpsl_symbol_invalid")
                try:
                    created_ms = int(str(item.get("time")))
                except (TypeError, ValueError, OverflowError):
                    raise ToobitV2OrderError("toobit_history_tpsl_time_invalid") from None
                if created_ms < int(start_time_ms) or created_ms > int(end_time_ms):
                    raise ToobitV2OrderError("toobit_history_tpsl_outside_requested_window")
                numeric_id = int(order_id)
                if cursor is not None and numeric_id >= int(cursor):
                    raise ToobitV2OrderError("toobit_history_tpsl_cursor_not_exclusive")
                if order_id in rows_by_id:
                    raise ToobitV2OrderError("toobit_history_tpsl_duplicate_order_id")
                executed_id = str(item.get("executedOrderId") or "0").strip()
                if not re.fullmatch(r"[0-9]{1,32}", executed_id):
                    raise ToobitV2OrderError("toobit_history_tpsl_executed_order_id_invalid")
                rows_by_id[order_id] = dict(item)
                numeric_ids.append(numeric_id)
            if numeric_ids != sorted(numeric_ids, reverse=True):
                raise ToobitV2OrderError("toobit_history_tpsl_page_order_invalid")
            if len(page) < int(page_size):
                rows = sorted(rows_by_id.values(), key=lambda item: int(str(item["orderId"])), reverse=True)
                return {"code": 200, "data": rows, "source": "V1_HISTORY_TPSL_ORDERS_PAGED"}
            if not numeric_ids:
                raise ToobitV2OrderError("toobit_history_tpsl_empty_full_page")
            next_cursor = str(min(numeric_ids))
            if next_cursor in seen_cursors or next_cursor == cursor:
                raise ToobitV2OrderError("toobit_history_tpsl_cursor_stalled")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise ToobitV2OrderError("toobit_history_tpsl_page_limit_reached")

    async def list_history_orders_v2_all(
        self, *, start_time_ms: int, end_time_ms: int,
        page_size: int = 1000, max_pages: int = 20,
        symbol: str | None = None,
    ) -> dict[str, Any]:
        """Read account-wide V2 regular order history with exclusive orderId pagination."""
        if isinstance(start_time_ms, bool) or int(start_time_ms) <= 0:
            raise ValueError("invalid_history_order_start_time")
        if isinstance(end_time_ms, bool) or int(end_time_ms) < int(start_time_ms):
            raise ValueError("invalid_history_order_end_time")
        if isinstance(page_size, bool) or not 1 <= int(page_size) <= 1000:
            raise ValueError("invalid_history_order_page_size")
        if isinstance(max_pages, bool) or not 1 <= int(max_pages) <= 100:
            raise ValueError("invalid_history_order_max_pages")
        params: dict[str, Any] = {
            "category": "USDT", "startTime": int(start_time_ms),
            "endTime": int(end_time_ms), "limit": int(page_size),
        }
        if symbol is not None:
            normalized = str(symbol).upper()
            if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized):
                raise ValueError("invalid_futures_symbol")
            params["symbol"] = normalized
        return await self._list_v2_history_pages(
            path="/api/v2/futures/history-orders", operation="toobit_history_orders_v2",
            params=params, page_size=page_size, max_pages=max_pages,
        )

    async def list_history_algo_orders_v2_all(
        self, *, start_time_ms: int, end_time_ms: int, stop_category: str,
        page_size: int = 1000, max_pages: int = 20,
        symbol: str | None = None,
    ) -> dict[str, Any]:
        """Read account-wide V2 terminal conditional orders, including TP/SL execution IDs."""
        normalized_category = str(stop_category).upper()
        if normalized_category not in {"STOP", "STOP_PROFIT_LOSS"}:
            raise ValueError("invalid_history_algo_stop_category")
        if isinstance(start_time_ms, bool) or int(start_time_ms) <= 0:
            raise ValueError("invalid_algo_history_start_time")
        if isinstance(end_time_ms, bool) or int(end_time_ms) < int(start_time_ms):
            raise ValueError("invalid_algo_history_end_time")
        if isinstance(page_size, bool) or not 1 <= int(page_size) <= 1000:
            raise ValueError("invalid_algo_page_size")
        if isinstance(max_pages, bool) or not 1 <= int(max_pages) <= 100:
            raise ValueError("invalid_algo_max_pages")
        params: dict[str, Any] = {
            "stopCategory": normalized_category, "category": "USDT",
            "startTime": int(start_time_ms), "endTime": int(end_time_ms),
            "limit": int(page_size),
        }
        if symbol is not None:
            normalized = str(symbol).upper()
            if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized):
                raise ValueError("invalid_futures_symbol")
            params["symbol"] = normalized
        return await self._list_v2_history_pages(
            path="/api/v2/futures/history-algo-orders",
            operation=f"toobit_history_algo_orders_{normalized_category.lower()}",
            params=params, page_size=page_size, max_pages=max_pages,
        )

    async def list_open_orders(self, *, symbol: str) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", str(symbol).upper()):
            raise ValueError("invalid_futures_symbol")
        # Use Toobit's documented V1 USER_DATA openOrders endpoint for the
        # duplicate-order preflight. V2 order submission remains unchanged.
        # V1 returns BUY_OPEN/SELL_OPEN/BUY_CLOSE/SELL_CLOSE; normalize those
        # values to the V2 side + positionSide shape consumed by the adapter.
        query = self._signed_query({
            "symbol": str(symbol).upper(),
            "limit": 1000,
            "category": "USDT",
        })
        try:
            response = await self._http.get(
                f"/api/v1/futures/openOrders?{query}", headers=self._headers()
            )
        except httpx.RequestError as exc:
            raise ToobitV2OrderError(
                f"toobit_transport_error:{type(exc).__name__}"
            ) from None
        if response.is_error:
            return self._decode(response)
        try:
            payload = response.json()
        except ValueError:
            raise ToobitV2OrderError("toobit_invalid_json_response") from None
        if isinstance(payload, dict):
            if payload.get("code") not in (None, 0, "0", "SUCCESS", 200, "200"):
                raise ToobitV2OrderError(
                    f"toobit_rejected_request:{_safe_text(payload.get('code'))}:"
                    f"{_safe_text(payload.get('msg'))}"
                )
            rows = payload.get("data")
        else:
            rows = payload
        if not isinstance(rows, list):
            raise ToobitV2OrderError("toobit_unexpected_open_orders_shape")
        side_map = {
            "BUY_OPEN": ("BUY", "LONG"),
            "SELL_OPEN": ("SELL", "SHORT"),
            "BUY_CLOSE": ("BUY", "SHORT"),
            "SELL_CLOSE": ("SELL", "LONG"),
        }
        normalized_rows = []
        for row in rows:
            if not isinstance(row, dict):
                raise ToobitV2OrderError("toobit_unexpected_open_order_row")
            normalized = dict(row)
            raw_side = str(normalized.get("side", "")).upper()
            if raw_side in side_map:
                normalized["side"], normalized["positionSide"] = side_map[raw_side]
            normalized_rows.append(normalized)
        return {"code": 0, "data": normalized_rows}

    async def list_open_orders_all(self) -> dict[str, Any]:
        """Read the account-wide open regular-order snapshot without mutations.

        The endpoint's response is bounded at 1000 rows. A saturated response is
        rejected rather than treated as complete because omitted pending entries
        could consume additional portfolio risk.
        """
        query = self._signed_query({"limit": 1000, "category": "USDT"})
        try:
            response = await self._http.get(
                f"/api/v1/futures/openOrders?{query}", headers=self._headers()
            )
        except httpx.RequestError as exc:
            raise ToobitV2OrderError(
                f"toobit_open_orders_all_transport:{type(exc).__name__}"
            ) from None
        if response.is_error:
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            code = payload.get("code") if isinstance(payload, dict) else None
            message = payload.get("msg") if isinstance(payload, dict) else None
            raise ToobitV2OrderError(
                f"toobit_open_orders_all_http_{response.status_code}:"
                f"{_safe_text(code)}:{_safe_text(message)}"
            )
        try:
            payload = response.json()
        except ValueError:
            raise ToobitV2OrderError("toobit_open_orders_all_invalid_json") from None
        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict):
            if payload.get("code") not in (None, 0, "0", "SUCCESS", 200, "200"):
                raise ToobitV2OrderError(
                    f"toobit_open_orders_all_rejected:{_safe_text(payload.get('code'))}:"
                    f"{_safe_text(payload.get('msg'))}"
                )
            rows = payload.get("data")
        else:
            rows = None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ToobitV2OrderError("toobit_open_orders_all_unexpected_shape")
        if len(rows) >= 1000:
            raise ToobitV2OrderError("toobit_open_orders_all_snapshot_may_be_truncated")
        side_map = {
            "BUY_OPEN": ("BUY", "LONG"),
            "SELL_OPEN": ("SELL", "SHORT"),
            "BUY_CLOSE": ("BUY", "SHORT"),
            "SELL_CLOSE": ("SELL", "LONG"),
        }
        normalized_rows = []
        for row in rows:
            normalized = dict(row)
            raw_side = str(normalized.get("side", "")).upper()
            if raw_side in side_map:
                normalized["side"], normalized["positionSide"] = side_map[raw_side]
            normalized_rows.append(normalized)
        return {"code": 200, "data": normalized_rows, "source": "V1_ACCOUNT_OPEN_ORDERS"}

    async def get_algo_order(self, *, order_id: str) -> dict[str, Any]:
        """Read one TP/SL or plan order by its exact exchange order ID."""
        normalized_id = str(order_id).strip()
        if not re.fullmatch(r"[0-9]{1,32}", normalized_id):
            raise ValueError("invalid_tpsl_order_id")
        query = self._signed_query({"orderId": normalized_id, "category": "USDT"})
        try:
            response = await self._http.get(
                f"/api/v2/futures/algo-order?{query}", headers=self._headers()
            )
        except httpx.RequestError as exc:
            raise ToobitV2OrderError(
                f"toobit_v2_algo_order_read_transport:{type(exc).__name__}"
            ) from None
        payload = self._decode(response)
        data = payload.get("data")
        if not isinstance(data, dict) or str(data.get("orderId", "")) != normalized_id:
            raise ToobitV2OrderError("toobit_v2_algo_order_read_identity_mismatch")
        return payload

    async def list_open_algo_orders_all(
        self, *, symbol: str | None = None, page_size: int = 20, max_pages: int = 20
    ) -> dict[str, Any]:
        """Read every open TP/SL page using the endpoint's default page size.

        Use a conservative documented page size and explicit USDT-M category.
        Avoid the maximum 1000-row request while retaining cursor pagination.
        """
        normalized = None if symbol is None else str(symbol).upper()
        if normalized is not None and not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized):
            raise ValueError("invalid_futures_symbol")
        if isinstance(page_size, bool) or not 1 <= int(page_size) <= 20:
            raise ValueError("invalid_algo_page_size")
        if isinstance(max_pages, bool) or not 1 <= int(max_pages) <= 100:
            raise ValueError("invalid_algo_max_pages")
        rows: list[dict[str, Any]] = []
        cursor = None
        seen_cursors: set[str] = set()
        for _ in range(int(max_pages)):
            params = {
                "stopCategory": "STOP_PROFIT_LOSS",
                "limit": int(page_size),
                "category": "USDT",
            }
            if normalized is not None:
                params["symbol"] = normalized
            if cursor is not None:
                params["orderId"] = cursor
            query = self._signed_query(params)
            try:
                response = await self._http.get(
                    f"/api/v2/futures/open-algo-orders?{query}", headers=self._headers()
                )
            except httpx.RequestError as exc:
                raise ToobitV2OrderError(
                    f"toobit_v2_open_algo_page_transport:{type(exc).__name__}"
                ) from None
            try:
                payload = self._decode(response)
            except ToobitV2OrderError as exc:
                # Toobit documents V1 openOrders with type=STOP_PROFIT_LOSS as
                # a read-only compatibility path for effective TP/SL orders.
                # Fall back only for the exchange's invalid-parameter response;
                # transport/auth/other errors remain visible and fail closed.
                if ":-1130:" not in str(exc):
                    raise
                return await self._list_open_tpsl_orders_v1(normalized=normalized)
            page = payload.get("data")
            if not isinstance(page, list) or any(not isinstance(item, dict) for item in page):
                raise ToobitV2OrderError("toobit_v2_open_algo_unexpected_shape")
            rows.extend(page)
            if len(page) < int(page_size):
                matching = rows if normalized is None else [
                    item for item in rows if str(item.get("symbol", "")).upper() == normalized
                ]
                return {
                    "code": 200,
                    "data": matching,
                    "source": "V2_OPEN_ALGO_ORDERS_PAGED",
                }
            next_cursor = str(page[-1].get("orderId") or "").strip()
            if not next_cursor or next_cursor in seen_cursors or next_cursor == cursor:
                raise ToobitV2OrderError("toobit_v2_open_algo_cursor_stalled")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise ToobitV2OrderError("toobit_v2_open_algo_page_limit_reached")

    async def _list_open_tpsl_orders_v1(
        self, *, normalized: str | None, page_size: int = 1000, max_pages: int = 20
    ) -> dict[str, Any]:
        """Read the complete effective TP/SL snapshot through V1 orderId pagination.

        V1 openOrders returns the latest outstanding rows when orderId is omitted.
        Supplying the last row's orderId retrieves older rows, so a saturated page
        must be followed rather than treated as the whole account snapshot.
        """
        if isinstance(page_size, bool) or not 1 <= int(page_size) <= 1000:
            raise ValueError("invalid_v1_open_orders_page_size")
        if isinstance(max_pages, bool) or not 1 <= int(max_pages) <= 100:
            raise ValueError("invalid_v1_open_orders_max_pages")
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(int(max_pages)):
            params = {
                "type": "STOP_PROFIT_LOSS",
                "limit": int(page_size),
                "category": "USDT",
            }
            if normalized is not None:
                params["symbol"] = normalized
            if cursor is not None:
                params["orderId"] = cursor
            query = self._signed_query(params)
            try:
                response = await self._http.get(
                    f"/api/v1/futures/openOrders?{query}", headers=self._headers()
                )
            except httpx.RequestError as exc:
                raise ToobitV2OrderError(
                    f"toobit_v1_open_tpsl_transport:{type(exc).__name__}"
                ) from None
            if response.is_error:
                self._decode(response)
            try:
                payload = response.json()
            except ValueError:
                raise ToobitV2OrderError("toobit_v1_open_tpsl_invalid_json") from None
            if isinstance(payload, dict):
                if payload.get("code") not in (None, 0, "0", "SUCCESS", 200, "200"):
                    raise ToobitV2OrderError(
                        f"toobit_v1_open_tpsl_rejected:{_safe_text(payload.get('code'))}:"
                        f"{_safe_text(payload.get('msg'))}"
                    )
                page = payload.get("data")
            else:
                page = payload
            if not isinstance(page, list) or any(not isinstance(item, dict) for item in page):
                raise ToobitV2OrderError("toobit_v1_open_tpsl_unexpected_shape")
            rows.extend(page)
            if len(page) < int(page_size):
                normalized_rows = [_normalize_v1_tpsl_order(item) for item in rows]
                if normalized is not None:
                    normalized_rows = [
                        item for item in normalized_rows
                        if str(item.get("symbol", "")).upper() == normalized
                    ]
                return {
                    "code": 200,
                    "data": normalized_rows,
                    "source": "V1_OPEN_TPSL_ORDERS_PAGED_FALLBACK",
                }
            next_cursor = str(page[-1].get("orderId") or "").strip()
            if not re.fullmatch(r"[0-9]{1,32}", next_cursor):
                raise ToobitV2OrderError("toobit_v1_open_tpsl_cursor_missing")
            if next_cursor in seen_cursors or next_cursor == cursor:
                raise ToobitV2OrderError("toobit_v1_open_tpsl_cursor_stalled")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise ToobitV2OrderError("toobit_v1_open_tpsl_page_limit_reached")

    async def list_history_algo_orders(
        self, *, symbol: str, start_time_ms: int, end_time_ms: int,
        page_size: int = 1000, max_pages: int = 20,
    ) -> dict[str, Any]:
        """Read all terminal TP/SL pages within an explicit submission-time window."""
        normalized = str(symbol).upper()
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized):
            raise ValueError("invalid_futures_symbol")
        if isinstance(start_time_ms, bool) or int(start_time_ms) <= 0:
            raise ValueError("invalid_algo_history_start_time")
        if isinstance(end_time_ms, bool) or int(end_time_ms) < int(start_time_ms):
            raise ValueError("invalid_algo_history_end_time")
        if isinstance(page_size, bool) or not 1 <= int(page_size) <= 1000:
            raise ValueError("invalid_algo_page_size")
        if isinstance(max_pages, bool) or not 1 <= int(max_pages) <= 100:
            raise ValueError("invalid_algo_max_pages")
        rows: list[dict[str, Any]] = []
        cursor = None
        seen_cursors: set[str] = set()
        for _ in range(int(max_pages)):
            params = {
                "stopCategory": "STOP_PROFIT_LOSS", "category": "USDT",
                "startTime": int(start_time_ms), "endTime": int(end_time_ms),
                "limit": int(page_size),
            }
            if cursor is not None:
                params["orderId"] = cursor
            query = self._signed_query(params)
            try:
                response = await self._http.get(
                    f"/api/v2/futures/history-algo-orders?{query}", headers=self._headers()
                )
            except httpx.RequestError as exc:
                raise ToobitV2OrderError(
                    f"toobit_v2_history_algo_page_transport:{type(exc).__name__}"
                ) from None
            payload = self._decode(response)
            page = payload.get("data")
            if not isinstance(page, list) or any(not isinstance(item, dict) for item in page):
                raise ToobitV2OrderError("toobit_v2_history_algo_unexpected_shape")
            rows.extend(page)
            if len(page) < int(page_size):
                return {
                    "code": 200,
                    "data": [item for item in rows if str(item.get("symbol", "")).upper() == normalized],
                    "source": "V2_HISTORY_ALGO_ORDERS_PAGED",
                }
            next_cursor = str(page[-1].get("orderId") or "").strip()
            if not next_cursor or next_cursor in seen_cursors or next_cursor == cursor:
                raise ToobitV2OrderError("toobit_v2_history_algo_cursor_stalled")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise ToobitV2OrderError("toobit_v2_history_algo_page_limit_reached")

    async def list_open_algo_orders(self, *, symbol: str) -> dict[str, Any]:
        """Read effective TP/SL orders through V1 openOrders type=STOP_PROFIT_LOSS."""
        normalized = str(symbol).upper()
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized):
            raise ValueError("invalid_futures_symbol")
        return await self.list_open_algo_orders_all(symbol=normalized, page_size=20, max_pages=20)

    async def amend_fixed_tpsl_order(
        self,
        *,
        order_id: str,
        symbol: str,
        client_order_id: str | None = None,
        full_position_close: bool = False,
        expected_current_stop_price: str | None = None,
        side: str,
        position_side: str,
        stop_order_type: str,
        quantity: str,
        stop_price: str,
        trigger_by: str,
    ) -> dict[str, Any]:
        """Amend one pre-verified fixed TP/SL order by its exact exchange ID.

        The exact order is read immediately before mutation. The V2 endpoint
        replaces it, so callers must persist the returned identity and verify
        the replacement before reporting protection.
        """
        if not self._mutations_enabled:
            raise LiveMutationDisabled("live_tpsl_amendment_disabled")
        normalized_id = str(order_id).strip()
        normalized_symbol = str(symbol).upper()
        normalized_side = str(side).upper()
        normalized_position_side = str(position_side).upper()
        normalized_leg = str(stop_order_type).upper()
        normalized_client_id = str(client_order_id or "").strip()
        if normalized_client_id and (
            len(normalized_client_id) > 36
            or not normalized_client_id.isascii()
            or any(ord(ch) < 33 or ord(ch) > 126 for ch in normalized_client_id)
        ):
            raise ValueError("invalid_tpsl_client_order_id")
        if not re.fullmatch(r"[0-9]{1,32}", normalized_id):
            raise ValueError("invalid_tpsl_order_id")
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized_symbol):
            raise ValueError("invalid_futures_symbol")
        if normalized_side not in {"BUY", "SELL"}:
            raise ValueError("invalid_tpsl_side")
        if normalized_position_side not in {"LONG", "SHORT"}:
            raise ValueError("invalid_tpsl_position_side")
        if normalized_leg not in {"STOP_LOSS", "TAKE_PROFIT"}:
            raise ValueError("invalid_tpsl_stop_order_type")
        try:
            qty = Decimal(str(quantity))
            price = Decimal(str(stop_price))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("invalid_tpsl_amendment_numeric") from None
        if not qty.is_finite() or qty < 0 or (qty == 0 and full_position_close is not True):
            raise ValueError("tpsl_amendment_quantity_must_be_positive")
        if not isinstance(full_position_close, bool):
            raise ValueError("invalid_full_position_close_flag")
        if not price.is_finite() or price <= 0:
            raise ValueError("tpsl_amendment_stop_price_must_be_positive")
        if trigger_by not in {"MARK_PRICE", "CONTRACT_PRICE"}:
            raise ValueError("invalid_tpsl_amendment_trigger_by")

        # Fresh V1 openOrders snapshot is the compatibility read path for
        # attached TP/SL orders. Match both exchange identities and the full
        # protection geometry; never amend by symbol/side alone.
        try:
            snapshot = await self._list_open_tpsl_orders_v1(normalized=normalized_symbol)
        except Exception as exc:
            raise ToobitV2OrderError(
                f"toobit_tpsl_preflight_snapshot_failed:{type(exc).__name__}"
            ) from None
        rows = snapshot.get("data") if isinstance(snapshot, dict) else None
        if not isinstance(rows, list):
            raise ToobitV2OrderError("toobit_tpsl_preflight_snapshot_invalid")
        matches = [
            row for row in rows
            if isinstance(row, dict)
            and str(row.get("orderId", "")).strip() == normalized_id
            and (
                not normalized_client_id
                or str(row.get("clientOrderId", "")).strip() == normalized_client_id
            )
        ]
        if len(matches) != 1:
            raise ToobitV2OrderError("toobit_tpsl_preflight_missing_or_ambiguous")
        lookup = matches[0]
        expected = {
            "symbol": normalized_symbol,
            "side": normalized_side,
            "positionSide": normalized_position_side,
            "stopOrderType": normalized_leg,
            "status": "ORDER_NEW",
            "stopType": "FIXED_STOP",
            "triggerBy": trigger_by,
            "origQty": "0" if full_position_close else format(qty, "f"),
        }
        for field, value in expected.items():
            actual = str(lookup.get(field, "") or "")
            if field == "triggerBy" and not actual:
                actual = "CONTRACT_PRICE"
            if actual.upper() != value.upper():
                raise ToobitV2OrderError(f"toobit_tpsl_preflight_mismatch:{field}")
        try:
            original_quantity = Decimal(str(lookup.get("origQty")))
            expected_quantity = Decimal("0") if full_position_close else qty
        except (InvalidOperation, TypeError, ValueError):
            raise ToobitV2OrderError("toobit_tpsl_preflight_invalid_quantity") from None
        if not original_quantity.is_finite() or original_quantity != expected_quantity:
            raise ToobitV2OrderError("toobit_tpsl_preflight_mismatch:origQty")
        if expected_current_stop_price is not None:
            try:
                actual_stop_price = Decimal(str(lookup.get("stopPrice")))
                expected_stop_price = Decimal(str(expected_current_stop_price))
            except (InvalidOperation, TypeError, ValueError):
                raise ToobitV2OrderError("toobit_tpsl_preflight_invalid_stop_price") from None
            if not actual_stop_price.is_finite() or actual_stop_price != expected_stop_price:
                raise ToobitV2OrderError("toobit_tpsl_preflight_mismatch:stopPrice")
        if str(lookup.get("type", "")).upper() not in {
            "STOP_PROFIT_LOSS", "STOP_PROFIT_LOSS_MARKET",
        }:
            raise ToobitV2OrderError("toobit_tpsl_preflight_wrong_order_family")

        # Toobit documents this conditional-order amendment as signed
        # endpoint parameters (query string), not a JSON business body.
        params = {
            "orderId": normalized_id,
            "type": "STOP_PROFIT_LOSS",
            "stopPrice": format(price, "f"),
            "category": "USDT",
        }
        query = self._signed_query(params)
        try:
            response = await self._http.post(
                f"/api/v1/futures/order/update?{query}",
                headers=self._headers(),
            )
        except httpx.RequestError as exc:
            raise ToobitV2OrderError(
                f"toobit_tpsl_amendment_state_unknown:{type(exc).__name__}"
            ) from None
        payload = self._decode(response)
        data = payload.get("data")
        if isinstance(data, dict):
            returned_id = str(data.get("orderId") or "").strip()
            returned_client_id = str(data.get("clientOrderId") or "").strip()
            if returned_id and returned_client_id:
                for field, value in {
                    "symbol": normalized_symbol, "side": normalized_side,
                    "positionSide": normalized_position_side,
                    "stopOrderType": normalized_leg, "status": "ORDER_NEW",
                    "stopPrice": format(price, "f"), "triggerBy": trigger_by,
                }.items():
                    actual = str(data.get(field, "") or "")
                    if field == "triggerBy" and not actual:
                        actual = "CONTRACT_PRICE"
                    if actual.upper() != value.upper():
                        raise ToobitV2OrderError(f"toobit_tpsl_amendment_response_mismatch:{field}")
                try:
                    returned_quantity = Decimal(str(data.get("origQty")))
                    expected_quantity = Decimal("0") if full_position_close else qty
                except (InvalidOperation, TypeError, ValueError):
                    raise ToobitV2OrderError("toobit_tpsl_amendment_response_invalid_quantity") from None
                if not returned_quantity.is_finite() or returned_quantity != expected_quantity:
                    raise ToobitV2OrderError("toobit_tpsl_amendment_response_mismatch:origQty")
                return payload

        # Some successful V1 amendment responses omit the data object. Prove
        # the effective replacement from a fresh openOrders readback instead.
        try:
            readback = await self._list_open_tpsl_orders_v1(normalized=normalized_symbol)
        except Exception as exc:
            raise ToobitV2OrderError(
                f"toobit_tpsl_amendment_readback_failed:{type(exc).__name__}"
            ) from None
        readback_rows = readback.get("data") if isinstance(readback, dict) else None
        if not isinstance(readback_rows, list):
            raise ToobitV2OrderError("toobit_tpsl_amendment_readback_invalid")
        expected_quantity = Decimal("0") if full_position_close else qty
        matches = []
        for row in readback_rows:
            if not isinstance(row, dict):
                continue
            try:
                row_price = Decimal(str(row.get("stopPrice")))
                row_quantity = Decimal(str(row.get("origQty")))
            except (InvalidOperation, TypeError, ValueError):
                continue
            row_trigger = str(row.get("triggerBy") or "CONTRACT_PRICE").upper()
            if (
                str(row.get("symbol", "")).upper() == normalized_symbol
                and str(row.get("side", "")).upper() == normalized_side
                and str(row.get("positionSide", "")).upper() == normalized_position_side
                and str(row.get("stopOrderType", "")).upper() == normalized_leg
                and str(row.get("status", "")).upper() == "ORDER_NEW"
                and str(row.get("stopType", "")).upper() == "FIXED_STOP"
                and row_trigger == trigger_by
                and row_price.is_finite() and row_price == price
                and row_quantity.is_finite() and row_quantity == expected_quantity
                and str(row.get("orderId") or "").strip()
                and str(row.get("clientOrderId") or "").strip()
            ):
                matches.append(row)
        if len(matches) != 1:
            raise ToobitV2OrderError("toobit_tpsl_amendment_readback_missing_or_ambiguous")
        payload["data"] = matches[0]
        payload["readback_source"] = "V1_OPEN_ORDERS"
        return payload

    async def set_trading_stop(
        self,
        *,
        symbol: str,
        side: str,
        stop_loss: str | None = None,
        take_profit: str | None = None,
        sl_trigger_by: str = "CONTRACT_PRICE",
        tp_trigger_by: str = "CONTRACT_PRICE",
        sl_size: str | None = None,
        tp_size: str | None = None,
    ) -> dict[str, Any]:
        """Set fixed TP/SL for an already-open USDT-M position (V1 endpoint)."""
        if not self._mutations_enabled:
            raise LiveMutationDisabled("live_position_protection_disabled")
        normalized = str(symbol).upper()
        normalized_side = str(side).upper()
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized):
            raise ValueError("invalid_futures_symbol")
        if normalized_side not in {"LONG", "SHORT"}:
            raise ValueError("invalid_position_side")
        if stop_loss is None and take_profit is None:
            raise ValueError("at_least_one_protection_price_required")
        for field, value in (("stop_loss", stop_loss), ("take_profit", take_profit),
                             ("sl_size", sl_size), ("tp_size", tp_size)):
            if value is not None:
                try:
                    number = Decimal(str(value))
                except (InvalidOperation, TypeError, ValueError):
                    raise ValueError(f"invalid_{field}") from None
                if not number.is_finite() or number <= 0:
                    raise ValueError(f"invalid_{field}")
        if sl_size is not None and stop_loss is None:
            raise ValueError("sl_size_requires_stop_loss")
        if tp_size is not None and take_profit is None:
            raise ValueError("tp_size_requires_take_profit")
        if sl_trigger_by not in {"CONTRACT_PRICE", "MARK_PRICE"}:
            raise ValueError("invalid_sl_trigger_by")
        if tp_trigger_by not in {"CONTRACT_PRICE", "MARK_PRICE"}:
            raise ValueError("invalid_tp_trigger_by")
        params: dict[str, Any] = {
            "symbol": normalized,
            "side": normalized_side,
            "category": "USDT",
        }
        if stop_loss is not None:
            params["stopLoss"] = str(stop_loss)
            params["slTriggerBy"] = sl_trigger_by
        if take_profit is not None:
            params["takeProfit"] = str(take_profit)
            params["tpTriggerBy"] = tp_trigger_by
        if sl_size is not None:
            params["slSize"] = str(sl_size)
        if tp_size is not None:
            params["tpSize"] = str(tp_size)
        query = self._signed_query(params)
        try:
            response = await self._http.post(
                f"/api/v1/futures/position/trading-stop?{query}",
                headers=self._headers(),
            )
        except httpx.RequestError as exc:
            raise ToobitV2OrderError(
                f"toobit_trading_stop_state_unknown:{type(exc).__name__}"
            ) from None
        return self._decode(response)

    async def get_user_trades(
        self, *, symbol: str, start_time_ms: int, end_time_ms: int,
        limit: int = 1000, from_id: str | None = None,
    ) -> dict[str, Any]:
        """Read one documented V1 futures trade-history page for a symbol."""
        normalized = str(symbol).upper()
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized):
            raise ValueError("invalid_futures_symbol")
        if (
            isinstance(start_time_ms, bool) or isinstance(end_time_ms, bool)
            or not isinstance(start_time_ms, int) or not isinstance(end_time_ms, int)
            or start_time_ms <= 0 or end_time_ms < start_time_ms
        ):
            raise ValueError("invalid_trade_history_time_range")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("invalid_trade_history_limit")
        params: dict[str, Any] = {
            "symbol": normalized,
            "startTime": start_time_ms,
            "endTime": end_time_ms,
            "limit": limit,
            "category": "USDT",
        }
        if from_id is not None:
            cursor = str(from_id).strip()
            if not cursor.isdigit() or int(cursor) <= 0:
                raise ValueError("invalid_trade_history_cursor")
            params["fromId"] = cursor
        response = await self._readonly_get_with_retry(
            "/api/v1/futures/userTrades", params,
            operation="toobit_user_trades",
        )
        if response.is_error:
            return self._decode(response)
        try:
            payload = response.json()
        except ValueError:
            raise ToobitV2OrderError("toobit_user_trades_invalid_json") from None
        rows = payload if isinstance(payload, list) else (
            payload.get("data") if isinstance(payload, dict) else None
        )
        if isinstance(payload, dict) and payload.get("code") not in (
            None, 0, "0", "SUCCESS", 200, "200"
        ):
            raise ToobitV2OrderError(
                f"toobit_user_trades_rejected:{_safe_text(payload.get('code'))}:"
                f"{_safe_text(payload.get('msg'))}"
            )
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ToobitV2OrderError("toobit_user_trades_unexpected_shape")
        return {"code": 200, "data": rows}

    async def get_futures_balance_flow(
        self, *, start_time_ms: int, end_time_ms: int,
        symbol: str | None = None, limit: int = 1000,
        from_id: str | None = None,
    ) -> dict[str, Any]:
        """Read a V1 USDT-M futures balance-flow page, optionally scoped to a symbol."""
        normalized = None if symbol is None else str(symbol).upper()
        if normalized is not None and not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized):
            raise ValueError("invalid_futures_symbol")
        if (
            isinstance(start_time_ms, bool) or isinstance(end_time_ms, bool)
            or not isinstance(start_time_ms, int) or not isinstance(end_time_ms, int)
            or start_time_ms <= 0 or end_time_ms < start_time_ms
        ):
            raise ValueError("invalid_balance_flow_time_range")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("invalid_balance_flow_limit")
        params: dict[str, Any] = {
            "startTime": start_time_ms,
            "endTime": end_time_ms,
            "limit": limit,
            "category": "USDT",
        }
        if normalized is not None:
            params["symbol"] = normalized
        if from_id is not None:
            cursor = str(from_id).strip()
            if not cursor.isdigit() or int(cursor) <= 0:
                raise ValueError("invalid_balance_flow_cursor")
            params["fromId"] = cursor
        response = await self._readonly_get_with_retry(
            "/api/v1/futures/balanceFlow", params,
            operation="toobit_balance_flow",
        )
        if response.is_error:
            return self._decode(response)
        try:
            payload = response.json()
        except ValueError:
            raise ToobitV2OrderError("toobit_balance_flow_invalid_json") from None
        rows = payload if isinstance(payload, list) else (
            payload.get("data") if isinstance(payload, dict) else None
        )
        if isinstance(payload, dict) and payload.get("code") not in (
            None, 0, "0", "SUCCESS", 200, "200"
        ):
            raise ToobitV2OrderError(
                f"toobit_balance_flow_rejected:{_safe_text(payload.get('code'))}:"
                f"{_safe_text(payload.get('msg'))}"
            )
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ToobitV2OrderError("toobit_balance_flow_unexpected_shape")
        return {"code": 200, "data": rows}

    async def get_commission_rate(self, *, symbol: str) -> dict[str, Any]:
        """Read the account's current Toobit USDT-M maker/taker fee rates."""
        normalized = str(symbol).upper()
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized):
            raise ValueError("invalid_futures_symbol")
        query = self._signed_query({"symbol": normalized})
        try:
            response = await self._http.get(
                f"/api/v1/futures/commissionRate?{query}",
                headers=self._headers(),
            )
        except httpx.RequestError as exc:
            raise ToobitV2OrderError(
                f"toobit_commission_rate_transport:{type(exc).__name__}"
            ) from None
        if response.is_error:
            return self._decode(response)
        try:
            payload = response.json()
        except ValueError:
            raise ToobitV2OrderError("toobit_commission_rate_invalid_json") from None
        if not isinstance(payload, dict):
            raise ToobitV2OrderError("toobit_commission_rate_unexpected_shape")
        if payload.get("code") not in (None, 0, "0", "SUCCESS", 200, "200"):
            raise ToobitV2OrderError(
                f"toobit_commission_rate_rejected:{_safe_text(payload.get('code'))}:"
                f"{_safe_text(payload.get('msg'))}"
            )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        required = ("openMakerFee", "openTakerFee", "closeMakerFee", "closeTakerFee")
        normalized_rates: dict[str, str] = {}
        for field in required:
            try:
                rate = Decimal(str(data[field]))
            except (KeyError, InvalidOperation, TypeError, ValueError):
                raise ToobitV2OrderError("toobit_commission_rate_missing_or_invalid") from None
            if not rate.is_finite() or rate < 0 or rate >= 1:
                raise ToobitV2OrderError("toobit_commission_rate_out_of_range")
            normalized_rates[field] = str(rate)
        return {"code": 200, "data": normalized_rates}

    async def get_funding_flows(
        self, *, start_time_ms: int, end_time_ms: int,
        limit: int = 1000, from_id: str | None = None,
    ) -> dict[str, Any]:
        """Read Toobit V2 USDT futures FUNDING_SETTLEMENT account flows."""
        if (
            isinstance(start_time_ms, bool) or isinstance(end_time_ms, bool)
            or not isinstance(start_time_ms, int) or not isinstance(end_time_ms, int)
            or start_time_ms <= 0 or end_time_ms < start_time_ms
        ):
            raise ValueError("invalid_funding_flow_time_range")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("invalid_funding_flow_limit")
        # The v2 account balance-flow endpoint does not use the futures
        # category parameter (it is reserved and documented as unused).
        # Sending category=USDT can be rejected by Toobit's parameter
        # validator with -1130; accountType + coin + flowType scope this
        # query to USDT futures funding settlements.
        params: dict[str, Any] = {
            "accountType": "FUTURES",
            "coin": "USDT",
            "flowType": "FUNDING_SETTLEMENT",
            "startTime": start_time_ms,
            "endTime": end_time_ms,
            "limit": limit,
        }
        if from_id is not None:
            cursor = str(from_id).strip()
            if not cursor.isdigit() or int(cursor) <= 0:
                raise ValueError("invalid_funding_flow_cursor")
            params["fromId"] = cursor
        response = await self._readonly_get_with_retry(
            "/api/v2/account/balance-flow", params,
            operation="toobit_funding_flow",
        )
        if response.is_error:
            return self._decode(response)
        try:
            payload = response.json()
        except ValueError:
            raise ToobitV2OrderError("toobit_funding_flow_invalid_json") from None
        if not isinstance(payload, dict) or payload.get("code") not in (
            None, 0, "0", "SUCCESS", 200, "200"
        ):
            code = payload.get("code") if isinstance(payload, dict) else "unknown"
            raise ToobitV2OrderError(
                f"toobit_funding_flow_rejected:{_safe_text(code)}"
            )
        rows = payload.get("data")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ToobitV2OrderError("toobit_funding_flow_unexpected_shape")
        return {"code": 200, "data": rows}

    async def get_positions(
        self, *, symbol: str, side: str
    ) -> dict[str, Any]:
        """Read one USDT-M position snapshot, including position and available contracts."""
        normalized = str(symbol).upper()
        normalized_side = str(side).upper()
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized):
            raise ValueError("invalid_futures_symbol")
        if normalized_side not in {"LONG", "SHORT"}:
            raise ValueError("invalid_position_side")
        query = self._signed_query({
            "symbol": normalized,
            "side": normalized_side,
            "category": "USDT",
        })
        try:
            response = await self._http.get(
                f"/api/v1/futures/positions?{query}",
                headers=self._headers(),
            )
        except httpx.RequestError as exc:
            raise ToobitV2OrderError(
                f"toobit_position_read_error:{type(exc).__name__}"
            ) from None
        if response.is_error:
            return self._decode(response)
        try:
            payload = response.json()
        except ValueError:
            raise ToobitV2OrderError("toobit_position_read_invalid_json") from None
        rows = payload if isinstance(payload, list) else (
            payload.get("data") if isinstance(payload, dict) else None
        )
        if isinstance(payload, dict) and payload.get("code") not in (
            None, 0, "0", "SUCCESS", 200, "200"
        ):
            raise ToobitV2OrderError(
                f"toobit_position_read_rejected:{_safe_text(payload.get('code'))}:"
                f"{_safe_text(payload.get('msg'))}"
            )
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ToobitV2OrderError("toobit_position_read_unexpected_shape")
        return {"code": 200, "data": rows}

    async def get_symbol_leverage(self, *, symbol: str) -> dict[str, Any]:
        """Read the configured leverage for one USDT-M contract."""
        normalized = str(symbol).upper()
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized):
            raise ValueError("invalid_futures_symbol")
        query = self._signed_query({"symbol": normalized})
        try:
            response = await self._http.get(
                f"/api/v1/futures/accountLeverage?{query}",
                headers=self._headers(),
            )
        except httpx.RequestError as exc:
            raise ToobitV2OrderError(
                f"toobit_leverage_read_error:{type(exc).__name__}"
            ) from None
        if response.is_error:
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            code = payload.get("code") if isinstance(payload, dict) else None
            message = payload.get("msg") if isinstance(payload, dict) else None
            raise ToobitV2OrderError(
                f"toobit_leverage_read_http_{response.status_code}:"
                f"{_safe_text(code)}:{_safe_text(message)}"
            )
        try:
            payload = response.json()
        except ValueError:
            raise ToobitV2OrderError("toobit_leverage_read_invalid_json") from None
        if isinstance(payload, list):
            return {"code": 200, "data": payload}
        return self._decode(response)

    async def set_symbol_leverage(self, *, symbol: str, leverage: str) -> dict[str, Any]:
        """Set a symbol's leverage once; ambiguous transport outcomes are never retried."""
        if not self._mutations_enabled:
            raise LiveMutationDisabled("live_leverage_change_disabled")
        normalized = str(symbol).upper()
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized):
            raise ValueError("invalid_futures_symbol")
        if isinstance(leverage, bool):
            raise ValueError("invalid_leverage")
        try:
            target = Decimal(str(leverage))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("invalid_leverage") from None
        if not target.is_finite() or target <= 0 or target != target.to_integral_value():
            raise ValueError("leverage_must_be_a_positive_integer")
        # Toobit's V1 Change Initial Leverage endpoint defines leverage as
        # an integer and uses the standard signed form-body request format.
        # The V2 route repeatedly returned -1130 in production despite sending
        # only its documented required parameters; use the documented V1
        # leverage endpoint, then verify the applied value via accountLeverage.
        query = self._signed_query(
            {
                "symbol": normalized,
                "leverage": str(int(target)),
            },
            include_recv_window=False,
        )
        try:
            response = await self._http.post(
                "/api/v1/futures/leverage",
                content=query.encode("ascii"),
                headers={
                    "X-BB-APIKEY": self._api_key,
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
        except httpx.RequestError as exc:
            raise ToobitV2OrderError(
                f"toobit_leverage_change_state_unknown:{type(exc).__name__}"
            ) from None
        return self._decode(response)

    async def get_close_order_v1(
        self, *, symbol: str, orig_client_order_id: str,
    ) -> dict[str, Any]:
        """Read a V1 close order by its unique client ID."""
        normalized_symbol = str(symbol).upper()
        client_id = str(orig_client_order_id)
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized_symbol):
            raise ValueError("invalid_futures_symbol")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", client_id):
            raise ValueError("invalid_client_order_id")
        query = self._signed_query({
            "symbol": normalized_symbol,
            "origClientOrderId": client_id,
            "category": "USDT",
        })
        try:
            response = await self._http.get(
                f"/api/v1/futures/order?{query}", headers=self._headers(),
            )
        except httpx.RequestError as exc:
            raise ToobitV2OrderError(
                f"toobit_v1_close_order_lookup_unknown:{type(exc).__name__}"
            ) from None
        return self._decode(response)

    async def cancel_close_order_v1(
        self, *, symbol: str, orig_client_order_id: str,
    ) -> dict[str, Any]:
        """Cancel the unfilled remainder of one V1 close order; never retry."""
        if not self._mutations_enabled:
            raise LiveMutationDisabled("live_partial_close_cancellation_disabled")
        normalized_symbol = str(symbol).upper()
        client_id = str(orig_client_order_id)
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized_symbol):
            raise ValueError("invalid_futures_symbol")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", client_id):
            raise ValueError("invalid_client_order_id")
        query = self._signed_query({
            "symbol": normalized_symbol,
            "origClientOrderId": client_id,
            "category": "USDT",
        })
        try:
            response = await self._http.delete(
                f"/api/v1/futures/order?{query}", headers=self._headers(),
            )
        except httpx.RequestError as exc:
            raise ToobitV2OrderError(
                f"toobit_v1_close_cancel_state_unknown:{type(exc).__name__}"
            ) from None
        return self._decode(response)

    async def create_close_order_v1(
        self,
        *,
        symbol: str,
        position_side: str,
        quantity: Any,
        new_client_order_id: str,
    ) -> dict[str, Any]:
        """Submit one explicit V1 partial-close market order; never retry.

        The caller must serialize this operation, persist its stage intent, and
        verify a fresh position/available-quantity snapshot immediately before
        calling. LONG maps only to SELL_CLOSE; SHORT maps only to BUY_CLOSE.
        Toobit documents market execution on this V1 endpoint as type=LIMIT
        with priceType=MARKET. This method deliberately does not accept a
        generic side or opening order semantics.
        """
        if not self._mutations_enabled:
            raise LiveMutationDisabled("live_partial_close_disabled")
        normalized_symbol = str(symbol).upper()
        normalized_position_side = str(position_side).upper()
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", normalized_symbol):
            raise ValueError("invalid_futures_symbol")
        if normalized_position_side not in {"LONG", "SHORT"}:
            raise ValueError("invalid_position_side")
        if isinstance(quantity, bool) or quantity is None:
            raise ValueError("invalid_close_quantity")
        try:
            qty = Decimal(str(quantity))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("invalid_close_quantity") from None
        if not qty.is_finite() or qty <= 0:
            raise ValueError("invalid_close_quantity")
        client_id = str(new_client_order_id)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", client_id):
            raise ValueError("invalid_client_order_id")

        params = {
            "symbol": normalized_symbol,
            "side": "SELL_CLOSE" if normalized_position_side == "LONG" else "BUY_CLOSE",
            "type": "LIMIT",
            "quantity": format(qty, "f"),
            "priceType": "MARKET",
            "newClientOrderId": client_id,
            "category": "USDT",
        }
        query = self._signed_query(params)
        try:
            # No automatic retry: a timeout can mean the partial close filled.
            response = await self._http.post(
                f"/api/v1/futures/order?{query}", headers=self._headers()
            )
        except httpx.RequestError as exc:
            raise ToobitV2OrderError(
                f"toobit_close_submission_state_unknown:{type(exc).__name__}"
            ) from None
        return self._decode(response)

    async def create_order(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if not self._mutations_enabled:
            raise LiveMutationDisabled("live_order_submission_disabled")
        if not isinstance(body, Mapping):
            raise ValueError("order_body_required")
        if body.get("category") != "USDT":
            raise ValueError("usdtm_order_category_required")
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", str(body.get("symbol", ""))):
            raise ValueError("invalid_futures_symbol")
        if body.get("side") not in {"BUY", "SELL"}:
            raise ValueError("invalid_order_side")
        if body.get("positionSide") not in {"LONG", "SHORT"}:
            raise ValueError("explicit_position_side_required")
        if (body.get("side"), body.get("positionSide")) not in {("BUY", "LONG"), ("SELL", "SHORT")}:
            raise ValueError("opening_side_position_mismatch")
        order_type = body.get("type")
        if order_type not in {"MARKET", "LIMIT"}:
            raise ValueError("invalid_order_type")
        if body.get("timeInForce") is not None and body.get("timeInForce") not in {"GTC", "FOK", "IOC", "POST_ONLY"}:
            raise ValueError("invalid_time_in_force")

        def positive_decimal(value: Any) -> bool:
            if isinstance(value, bool) or value is None:
                return False
            try:
                number = Decimal(str(value))
            except (InvalidOperation, TypeError, ValueError):
                return False
            return number.is_finite() and number > 0

        quantity = body.get("quantity")
        value_quantity = body.get("valueQuantity")
        if not (positive_decimal(quantity) or positive_decimal(value_quantity)):
            raise ValueError("positive_quantity_or_value_quantity_required")
        if quantity is not None and not positive_decimal(quantity):
            raise ValueError("invalid_quantity")
        if value_quantity is not None and not positive_decimal(value_quantity):
            raise ValueError("invalid_value_quantity")
        if order_type == "LIMIT":
            if not positive_decimal(body.get("price")):
                raise ValueError("limit_order_price_required")
        elif body.get("price") is not None:
            raise ValueError("market_order_must_omit_price")

        # Validate attached protection when supplied. The live adapter requires
        # both legs; the transport preserves the documented V2 fields verbatim.
        tp = body.get("takeProfit")
        sl = body.get("stopLoss")
        if (tp is None) != (sl is None):
            raise ValueError("take_profit_and_stop_loss_must_be_provided_together")
        if tp is not None:
            if not positive_decimal(tp) or not positive_decimal(sl):
                raise ValueError("invalid_attached_protection_price")
            for field in ("tpTriggerBy", "slTriggerBy"):
                if body.get(field, "MARK_PRICE") not in {"CONTRACT_PRICE", "MARK_PRICE"}:
                    raise ValueError("invalid_attached_protection_trigger")
            for field in ("tpOrderType", "slOrderType"):
                if body.get(field, "MARKET") not in {"MARKET", "LIMIT"}:
                    raise ValueError("invalid_attached_protection_order_type")
            if body.get("tpOrderType", "MARKET") == "LIMIT" and not positive_decimal(body.get("tpLimitPrice")):
                raise ValueError("tp_limit_price_required")
            if body.get("slOrderType", "MARKET") == "LIMIT" and not positive_decimal(body.get("slLimitPrice")):
                raise ValueError("sl_limit_price_required")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", str(body.get("newClientOrderId", ""))):
            raise ValueError("client_order_id_required")
        # Toobit V2 regular orders use a compact JSON business body.
        # The signed URL query carries timestamp/recvWindow; the HMAC input
        # is the exact query string concatenated directly with the exact JSON
        # bytes (no separator), per the official V2 signing specification.
        wire_body = dict(body)
        wire_body.pop("category", None)  # USDT-M is the documented default.
        compact_body = json.dumps(wire_body, separators=(",", ":"), ensure_ascii=True)
        # Send the complete order identity and execution fields in both
        # the signed query and compact JSON body. Production responses showed
        # the V2 gateway validating "symbol" and then "side" from query
        # parameters before it decoded the JSON body. Duplicating the exact
        # validated values in both locations is supported by Toobit's mixed
        # query/body signing rules; query values take precedence.
        query_params: dict[str, Any] = {
            "timestamp": int(time.time() * 1000),
            "recvWindow": self._recv_window,
            "symbol": str(body["symbol"]).upper(),
            "side": str(body["side"]).upper(),
            "positionSide": str(body["positionSide"]).upper(),
            "type": str(body["type"]).upper(),
            "newClientOrderId": str(body["newClientOrderId"]),
        }
        for field in ("quantity", "valueQuantity", "price", "timeInForce"):
            if body.get(field) is not None:
                query_params[field] = str(body[field])
        unsigned_query = urlencode(query_params)
        signature = hmac.new(
            self._api_secret,
            (unsigned_query + compact_body).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        try:
            # No automatic retry: a timeout can mean the exchange accepted the order.
            response = await self._http.post(
                f"{ORDER_PATH}?{unsigned_query}&signature={signature}",
                content=compact_body.encode("utf-8"),
                headers={
                    "X-BB-APIKEY": self._api_key,
                    "Content-Type": "application/json",
                },
            )
        except httpx.RequestError as exc:
            raise ToobitV2OrderError(
                f"toobit_submission_state_unknown:{type(exc).__name__}"
            ) from None
        return self._decode(response)

    async def cancel_order(
        self, *, symbol: str, orig_client_order_id: str
    ) -> dict[str, Any]:
        if not self._mutations_enabled:
            raise LiveMutationDisabled("live_order_cancellation_disabled")
        if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", str(symbol).upper()):
            raise ValueError("invalid_futures_symbol")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", str(orig_client_order_id)):
            raise ValueError("invalid_client_order_id")
        query = self._signed_query({
            "symbol": str(symbol).upper(),
            "origClientOrderId": str(orig_client_order_id),
        })
        try:
            # No automatic retry: reconcile with get_order after any ambiguous result.
            response = await self._http.delete(
                f"{ORDER_PATH}?{query}", headers=self._headers()
            )
        except httpx.RequestError as exc:
            raise ToobitV2OrderError(
                f"toobit_cancel_state_unknown:{type(exc).__name__}"
            ) from None
        return self._decode(response)
