import unittest
from decimal import Decimal
from unittest.mock import patch

from app.toobit_live_adapter import _ensure_saved_position_protection
from app.toobit_tpsl_lifecycle import ProtectionVerificationError


class FakeProtectionClient:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.set_calls = []
        self.closed = False

    async def get_positions(self, *, symbol, side):
        return {"code": 200, "data": [{
            "symbol": symbol, "side": side,
            "position": "1", "available": "1",
        }]}

    async def list_open_algo_orders_all(self, *, symbol):
        return {"code": 200, "data": list(self.rows)}

    async def set_trading_stop(self, **kwargs):
        self.set_calls.append(kwargs)
        for leg, price, order_id in (
            ("STOP_LOSS", kwargs.get("stop_loss"), "sl-new"),
            ("TAKE_PROFIT", kwargs.get("take_profit"), "tp-new"),
        ):
            if price is not None:
                self.rows.append({
                    "symbol": kwargs["symbol"],
                    "positionSide": kwargs["side"],
                    "side": "SELL" if kwargs["side"] == "LONG" else "BUY",
                    "status": "ORDER_NEW",
                    "stopOrderType": leg,
                    "triggerBy": "MARK_PRICE",
                    "origQty": "1",
                    "stopPrice": price,
                    "orderId": order_id,
                })
        return {"code": 200}

    async def aclose(self):
        self.closed = True


class ImmediateProtectionFallbackTests(unittest.IsolatedAsyncioTestCase):
    def _verifiers(self):
        return (
            patch(
                "app.toobit_live_adapter.verify_position_available_for_full_protection",
                return_value=Decimal("1"),
            ),
            patch(
                "app.toobit_live_adapter.verify_effective_stop_loss",
                return_value={"order_id": "sl-new", "stop_client_order_id": "sl-client-new"},
            ),
            patch(
                "app.toobit_live_adapter.verify_effective_take_profit",
                return_value={"order_id": "tp-new", "take_profit_client_order_id": "tp-client-new"},
            ),
        )

    async def test_missing_both_legs_are_set_once_and_exchange_readback_verified(self):
        client = FakeProtectionClient()
        p1, p2, p3 = self._verifiers()
        with p1, p2, p3:
            stop, target = await _ensure_saved_position_protection(
                client, symbol="BTC-SWAP-USDT", position_side="LONG",
                quantity=Decimal("1"), stop_loss="90", take_profit="120",
                trigger_by="MARK_PRICE",
            )
        self.assertEqual(len(client.set_calls), 1)
        self.assertEqual(client.set_calls[0]["stop_loss"], "90")
        self.assertEqual(client.set_calls[0]["take_profit"], "120")
        self.assertEqual(stop["order_id"], "sl-new")
        self.assertEqual(target["order_id"], "tp-new")
        self.assertEqual(len(client.rows), 2)

    async def test_existing_stop_is_preserved_and_only_missing_target_is_set(self):
        client = FakeProtectionClient([{
            "symbol": "BTC-SWAP-USDT", "positionSide": "LONG",
            "side": "SELL", "status": "ORDER_NEW",
            "stopOrderType": "STOP_LOSS", "triggerBy": "MARK_PRICE",
            "origQty": "1", "stopPrice": "90", "orderId": "sl-existing",
        }])
        p1, p2, p3 = self._verifiers()
        with p1, p2, p3:
            await _ensure_saved_position_protection(
                client, symbol="BTC-SWAP-USDT", position_side="LONG",
                quantity=Decimal("1"), stop_loss="90", take_profit="120",
                trigger_by="MARK_PRICE",
            )
        self.assertEqual(len(client.set_calls), 1)
        self.assertIsNone(client.set_calls[0]["stop_loss"])
        self.assertEqual(client.set_calls[0]["take_profit"], "120")

    async def test_duplicate_existing_protection_fails_closed_without_mutation(self):
        duplicate = {
            "symbol": "BTC-SWAP-USDT", "positionSide": "LONG",
            "side": "SELL", "status": "ORDER_NEW",
            "stopOrderType": "STOP_LOSS", "triggerBy": "MARK_PRICE",
            "origQty": "1", "stopPrice": "90",
        }
        client = FakeProtectionClient([duplicate, dict(duplicate)])
        p1, p2, p3 = self._verifiers()
        with p1, p2, p3:
            with self.assertRaises(ProtectionVerificationError):
                await _ensure_saved_position_protection(
                    client, symbol="BTC-SWAP-USDT", position_side="LONG",
                    quantity=Decimal("1"), stop_loss="90", take_profit="120",
                    trigger_by="MARK_PRICE",
                )
        self.assertEqual(client.set_calls, [])


if __name__ == "__main__":
    unittest.main()
