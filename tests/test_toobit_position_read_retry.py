import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException

from app import toobit_live_adapter as adapter


class _FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self.payload = payload or {"code": 200, "data": []}
        self.request = httpx.Request("GET", "https://api.toobit.com/api/v1/futures/positions")

    def raise_for_status(self):
        if self.status_code >= 400:
            response = httpx.Response(self.status_code, request=self.request)
            raise httpx.HTTPStatusError("exchange response", request=self.request, response=response)

    def json(self):
        return self.payload


class _FakeClient:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get(self, *args, **kwargs):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class ToobitPositionReadRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_retries_connect_timeout_and_returns_fresh_position_snapshot(self):
        client = _FakeClient([
            httpx.ConnectTimeout("connect timed out"),
            _FakeResponse(),
        ])
        with patch.object(adapter.httpx, "AsyncClient", return_value=client), patch.object(
            adapter, "parse_futures_positions", return_value=("position",)
        ), patch.object(adapter.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            result = await adapter._positions("key", "secret")

        self.assertEqual(result, ("position",))
        self.assertEqual(client.calls, 2)
        sleep.assert_awaited_once_with(0.25)

    async def test_retries_transient_server_error(self):
        client = _FakeClient([
            _FakeResponse(status_code=503),
            _FakeResponse(),
        ])
        with patch.object(adapter.httpx, "AsyncClient", return_value=client), patch.object(
            adapter, "parse_futures_positions", return_value=()
        ), patch.object(adapter.asyncio, "sleep", new_callable=AsyncMock):
            result = await adapter._positions("key", "secret")

        self.assertEqual(result, ())
        self.assertEqual(client.calls, 2)

    async def test_does_not_retry_authentication_or_client_errors(self):
        client = _FakeClient([_FakeResponse(status_code=401)])
        with patch.object(adapter.httpx, "AsyncClient", return_value=client), patch.object(
            adapter.asyncio, "sleep", new_callable=AsyncMock
        ) as sleep:
            with self.assertRaises(HTTPException) as raised:
                await adapter._positions("key", "secret")

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(client.calls, 1)
        sleep.assert_not_awaited()

    async def test_exhausted_transient_failures_return_sanitized_502(self):
        client = _FakeClient([
            httpx.ConnectTimeout("first"),
            httpx.ConnectTimeout("second"),
            httpx.ConnectTimeout("third"),
        ])
        with patch.object(adapter.httpx, "AsyncClient", return_value=client), patch.object(
            adapter.asyncio, "sleep", new_callable=AsyncMock
        ) as sleep:
            with self.assertRaises(HTTPException) as raised:
                await adapter._positions("key", "secret")

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(raised.exception.detail, "Unable to reconcile Toobit positions")
        self.assertEqual(client.calls, 3)
        self.assertEqual(sleep.await_count, 2)


if __name__ == "__main__":
    unittest.main()
