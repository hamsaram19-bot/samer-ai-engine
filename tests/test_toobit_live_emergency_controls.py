import os
import tempfile
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException, Response

from app import toobit_live_adapter as adapter
from app.live_kill_switch import DurableLiveKillSwitch


class FakeResponse:
    is_error = False

    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeHTTPClient:
    def __init__(self, response=None, error=None, **kwargs):
        self.response = response
        self.error = error
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def post(self, path, headers=None):
        self.calls.append((path, headers))
        if self.error:
            raise self.error
        return self.response


class LiveEmergencyControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_flash_close_stops_entries_and_confirms_flat_position(self):
        fake_http = FakeHTTPClient(FakeResponse({"code": 200, "orderId": "close-123"}))
        position = SimpleNamespace(
            symbol="BTC-SWAP-USDT",
            side="LONG",
            contracts=Decimal("3"),
        )
        with (
            patch.object(adapter, "_authorize"),
            patch.object(adapter, "_credentials", return_value=("key", "secret")),
            patch.object(adapter, "_db_path", return_value="/tmp/samer-test.db"),
            patch.object(adapter, "DurableLiveKillSwitch") as switch_cls,
            patch.object(adapter, "_positions", new=AsyncMock(side_effect=[[position], []])),
            patch.object(adapter.httpx, "AsyncClient", return_value=fake_http),
        ):
            response = Response()
            result = await adapter.flash_close_toobit_position(
                "BTC-SWAP-USDT", "LONG", response, None
            )

        switch_cls.return_value.stop.assert_called_once_with("OPERATOR_FLASH_CLOSE")
        self.assertEqual(len(fake_http.calls), 1)
        self.assertIn("/api/v1/futures/flashClose?", fake_http.calls[0][0])
        self.assertEqual(result["status"], "closed_and_position_reconciled")
        self.assertEqual(result["remaining_contracts"], "0")
        self.assertTrue(result["live_execution_blocked"])

    async def test_flash_close_never_retries_ambiguous_network_result(self):
        fake_http = FakeHTTPClient(
            error=httpx.ConnectError("simulated timeout")
        )
        position = SimpleNamespace(
            symbol="BTC-SWAP-USDT",
            side="SHORT",
            contracts=Decimal("2"),
        )
        with (
            patch.object(adapter, "_authorize"),
            patch.object(adapter, "_credentials", return_value=("key", "secret")),
            patch.object(adapter, "_db_path", return_value="/tmp/samer-test.db"),
            patch.object(adapter, "DurableLiveKillSwitch"),
            patch.object(adapter, "_positions", new=AsyncMock(return_value=[position])),
            patch.object(adapter.httpx, "AsyncClient", return_value=fake_http),
        ):
            with self.assertRaises(HTTPException) as raised:
                await adapter.flash_close_toobit_position(
                    "BTC-SWAP-USDT", "SHORT", Response(), None
                )

        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn("refresh_positions_before_retry", raised.exception.detail)
        self.assertEqual(len(fake_http.calls), 1)

    async def test_flash_close_reports_remaining_position_without_repeating(self):
        fake_http = FakeHTTPClient(FakeResponse({"code": 200, "orderId": "close-456"}))
        position = SimpleNamespace(
            symbol="ETH-SWAP-USDT",
            side="LONG",
            contracts=Decimal("0.4"),
        )
        with (
            patch.object(adapter, "_authorize"),
            patch.object(adapter, "_credentials", return_value=("key", "secret")),
            patch.object(adapter, "_db_path", return_value="/tmp/samer-test.db"),
            patch.object(adapter, "DurableLiveKillSwitch"),
            patch.object(adapter, "_positions", new=AsyncMock(side_effect=[[position], [position]])),
            patch.object(adapter.httpx, "AsyncClient", return_value=fake_http),
        ):
            response = Response()
            result = await adapter.flash_close_toobit_position(
                "ETH-SWAP-USDT", "LONG", response, None
            )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(result["status"], "close_submitted_unconfirmed")
        self.assertEqual(result["remaining_contracts"], "0.4")
        self.assertEqual(len(fake_http.calls), 1)

    async def test_flash_close_rejects_invalid_position_side_before_exchange_call(self):
        with patch.object(adapter, "_authorize"):
            with self.assertRaises(HTTPException) as raised:
                await adapter.flash_close_toobit_position(
                    "BTC-SWAP-USDT", "BOTH", Response(), None
                )
        self.assertEqual(raised.exception.status_code, 422)


class StoredProtectionRecoveryRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_stored_protection_recovery_requires_explicit_confirmation(self):
        with patch.object(adapter, "_authorize"):
            with self.assertRaises(HTTPException) as raised:
                await adapter.protect_existing_positions_from_stored_intents(
                    Response(), confirm=False, authorization=None
                )
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(raised.exception.detail, "explicit_protection_confirmation_required")


class DurableEmergencyStopRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_authenticated_stop_route_persists_blocked_state(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "samer.sqlite3")
            with (
                patch.object(adapter, "_authorize"),
                patch.object(adapter, "_db_path", return_value=path),
            ):
                result = await adapter.stop_toobit_live_execution(Response(), None)

            self.assertEqual(result["status"], "stopped")
            self.assertTrue(result["live_execution_blocked"])
            self.assertTrue(DurableLiveKillSwitch(path).status()["stopped"])


if __name__ == "__main__":
    unittest.main()
