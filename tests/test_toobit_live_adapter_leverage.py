import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app import toobit_live_adapter as adapter


class SymbolLeverageEnforcementTests(unittest.IsolatedAsyncioTestCase):
    def test_non_openable_contract_is_rejected_before_leverage_change(self):
        for status in ("ONLINE", "API_TRADE_FORBIDDEN", "OPEN_FORBIDDEN", "OFFLINE"):
            with self.subTest(status=status):
                with self.assertRaises(HTTPException) as raised:
                    adapter._require_openable_contract({"status": status, "can_open": False})
                self.assertEqual(raised.exception.status_code, 409)

    def test_close_forbidden_contract_can_still_be_opened(self):
        adapter._require_openable_contract({"status": "CLOSE_FORBIDDEN", "can_open": True})

    async def test_missing_symbol_setting_is_initialized_at_three_x_and_read_back(self):
        client = SimpleNamespace(
            get_symbol_leverage=AsyncMock(side_effect=[
                {"data": []},
                {"data": [{"symbolId": "BTC-SWAP-USDT", "leverage": "3"}]},
            ]),
            set_symbol_leverage=AsyncMock(return_value={
                "data": {"symbolId": "BTC-SWAP-USDT", "leverage": 3}
            }),
            aclose=AsyncMock(),
        )
        with (
            patch.object(adapter, "_positions", new=AsyncMock(return_value=[])),
            patch.object(adapter, "ToobitV2OrderClient", return_value=client),
        ):
            actual = await adapter._ensure_symbol_leverage_at_most_3x(
                "BTC-SWAP-USDT", "key", "secret"
            )
        self.assertEqual(actual, Decimal("3"))
        client.set_symbol_leverage.assert_awaited_once_with(
            symbol="BTC-SWAP-USDT", leverage="3"
        )
        self.assertEqual(client.get_symbol_leverage.await_count, 2)
        client.aclose.assert_awaited_once()

    async def test_existing_position_above_three_x_is_not_modified(self):
        position = SimpleNamespace(symbol="BTC-SWAP-USDT", leverage=Decimal("10"))
        with (
            patch.object(adapter, "_positions", new=AsyncMock(return_value=[position])),
            patch.object(adapter, "ToobitV2OrderClient") as client_class,
        ):
            with self.assertRaises(HTTPException) as raised:
                await adapter._ensure_symbol_leverage_at_most_3x(
                    "BTC-SWAP-USDT", "key", "secret"
                )
        self.assertEqual(raised.exception.status_code, 409)
        client_class.assert_not_called()

    async def test_existing_position_at_or_below_three_x_is_left_unchanged(self):
        position = SimpleNamespace(symbol="BTC-SWAP-USDT", leverage=Decimal("2"))
        with (
            patch.object(adapter, "_positions", new=AsyncMock(return_value=[position])),
            patch.object(adapter, "ToobitV2OrderClient") as client_class,
        ):
            actual = await adapter._ensure_symbol_leverage_at_most_3x(
                "BTC-SWAP-USDT", "key", "secret"
            )
        self.assertEqual(actual, Decimal("2"))
        client_class.assert_not_called()


if __name__ == "__main__":
    unittest.main()
