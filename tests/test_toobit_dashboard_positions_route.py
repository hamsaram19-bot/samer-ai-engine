import unittest
from decimal import Decimal
from unittest.mock import patch

from app.position_sync import FuturesPosition
from app import toobit_live_adapter as adapter


class ToobitDashboardPositionsRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_authenticated_read_only_exchange_positions(self):
        position = FuturesPosition(
            symbol="BTC-SWAP-USDT", side="LONG", contracts=Decimal("2"),
            available_contracts=Decimal("2"), average_price=Decimal("42000"),
            mark_price=Decimal("42100"), unrealized_pnl=Decimal("200"),
            leverage=Decimal("5"), margin_type="CROSSED",
        )
        with patch.object(adapter, "_authorize") as authorize, patch.object(
            adapter, "get_live_open_positions_readonly", return_value=(position,)
        ):
            result = await adapter.read_live_toobit_positions("Bearer test-token")
        authorize.assert_called_once_with("Bearer test-token")
        self.assertEqual(result["status"], "connected")
        self.assertEqual(result["mode"], "READ_ONLY_PRIVATE_POSITIONS")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["positions"][0]["symbol"], "BTC-SWAP-USDT")
        self.assertEqual(result["positions"][0]["contracts"], "2")
        self.assertEqual(result["positions"][0]["unrealized_pnl"], "200")

    async def test_empty_exchange_snapshot_is_valid(self):
        with patch.object(adapter, "_authorize"), patch.object(
            adapter, "get_live_open_positions_readonly", return_value=()
        ):
            result = await adapter.read_live_toobit_positions("Bearer test-token")
        self.assertEqual(result["status"], "connected")
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["positions"], [])


if __name__ == "__main__":
    unittest.main()
