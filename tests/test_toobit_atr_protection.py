import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import Response

import app.toobit_atr_protection as protection
from app.toobit_atr_protection import _supported_trigger_by, _trigger_by


class ToobitAtrProtectionTests(unittest.TestCase):
    def test_missing_trigger_by_uses_exchange_default(self):
        self.assertEqual(_trigger_by({}), "CONTRACT_PRICE")

    def test_explicit_trigger_by_is_preserved(self):
        self.assertEqual(_trigger_by({"triggerBy": "MARK_PRICE"}), "MARK_PRICE")

    def test_explicit_lowercase_trigger_is_normalized(self):
        self.assertEqual(_trigger_by({"triggerBy": "mark_price"}), "MARK_PRICE")

    def test_missing_trigger_by_is_supported_exchange_default(self):
        self.assertTrue(_supported_trigger_by({}))

    def test_both_documented_trigger_types_are_supported(self):
        self.assertTrue(_supported_trigger_by({"triggerBy": "MARK_PRICE"}))
        self.assertTrue(_supported_trigger_by({"triggerBy": "CONTRACT_PRICE"}))

    def test_unknown_trigger_type_is_rejected(self):
        self.assertFalse(_supported_trigger_by({"triggerBy": "LAST_PRICE"}))


class AtrProtectionRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_stop_is_preserved_and_only_missing_take_profit_is_added(self):
        position = SimpleNamespace(
            symbol="BTC-SWAP-USDT", side="LONG",
            contracts=Decimal("1"), available_contracts=Decimal("1"),
            average_price=Decimal("100"), mark_price=Decimal("105"),
        )
        existing_stop = {
            "orderId": "sl-1", "symbol": "BTC-SWAP-USDT",
            "positionSide": "LONG", "side": "SELL",
            "status": "ORDER_NEW", "stopOrderType": "STOP_LOSS",
            "origQty": "1", "stopPrice": "90",
            # triggerBy intentionally omitted: Toobit default is CONTRACT_PRICE.
        }
        take_profit = {
            "orderId": "tp-1", "symbol": "BTC-SWAP-USDT",
            "positionSide": "LONG", "side": "SELL",
            "status": "ORDER_NEW", "stopOrderType": "TAKE_PROFIT",
            "triggerBy": "MARK_PRICE", "origQty": "1", "stopPrice": "130",
        }

        class FakeClient:
            def __init__(self, *args, **kwargs):
                self.rows = [existing_stop]
                self.set_calls = []

            async def list_open_algo_orders(self, *, symbol):
                return {"code": 0, "data": list(self.rows)}

            async def set_trading_stop(self, **kwargs):
                self.set_calls.append(kwargs)
                self.rows.append(take_profit)
                return {"code": 0}

            async def get_positions(self, *, symbol, side):
                return {"code": 0, "data": [{
                    "symbol": symbol, "side": side,
                    "position": "1", "available": "1",
                }]}

            async def aclose(self):
                return None

        fake_client = FakeClient()
        with (
            patch.object(protection, "_authorize"),
            patch.object(protection, "get_live_open_positions_readonly", new=AsyncMock(return_value=[position])),
            patch.object(protection, "ToobitV2OrderClient", return_value=fake_client),
            patch.object(protection, "_atr_15m", new=AsyncMock(return_value=Decimal("10"))),
            patch.object(protection, "_contract_filters", new=AsyncMock(return_value=SimpleNamespace(tick_size=Decimal("0.1")))),
        ):
            response = Response()
            result = await protection.protect_uncovered_positions_from_atr(
                response=response, confirm=True, authorization="Bearer test",
            )

        self.assertEqual(result["verified"], 1)
        self.assertEqual(result["results"][0]["status"], "VERIFIED")
        self.assertEqual(len(fake_client.set_calls), 1)
        call = fake_client.set_calls[0]
        self.assertIsNone(call["stop_loss"])
        self.assertEqual(call["take_profit"], "130.0")
        self.assertEqual(call["symbol"], "BTC-SWAP-USDT")


if __name__ == "__main__":
    unittest.main()
