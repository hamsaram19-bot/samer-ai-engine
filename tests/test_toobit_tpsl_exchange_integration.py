import unittest

from app.toobit_tpsl_lifecycle import (
    ProtectionVerificationError,
    verify_effective_stop_loss_from_exchange,
)


class FakeToobitClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    async def get_positions(self, *, symbol, side):
        return {"code": 200, "data": [{
            "symbol": symbol,
            "side": side,
            "position": "0.01",
            "available": "0.01",
        }]}

    async def list_open_algo_orders(self, *, symbol):
        self.calls.append(symbol)
        return self.payload


class EffectiveStopExchangeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetches_and_verifies_exact_active_stop(self):
        client = FakeToobitClient({
            "code": 0,
            "data": [{
                "orderId": "algo-123",
                "clientOrderId": "toobit-generated-stop-id",
                "stopOrderType": "STOP_LOSS",
                "status": "ORDER_NEW",
                "symbol": "BTC-SWAP-USDT",
                "positionSide": "LONG",
                "side": "SELL",
                "triggerBy": "MARK_PRICE",
                "origQty": "0.01",
                "stopPrice": "64000",
            }],
        })
        result = await verify_effective_stop_loss_from_exchange(
            client,
            symbol="BTC-SWAP-USDT",
            position_side="LONG",
            close_side="SELL",
            quantity="0.01",
            stop_price="64000",
            trigger_by="MARK_PRICE",
        )
        self.assertEqual(client.calls, ["BTC-SWAP-USDT"])
        self.assertEqual(result["verified"], "true")

    async def test_missing_stop_fails_closed(self):
        client = FakeToobitClient({"code": 0, "data": []})
        with self.assertRaises(ProtectionVerificationError):
            await verify_effective_stop_loss_from_exchange(
                client,
                symbol="BTC-SWAP-USDT",
                    position_side="LONG",
                close_side="SELL",
                quantity="0.01",
                stop_price="64000",
                trigger_by="MARK_PRICE",
            )


if __name__ == "__main__":
    unittest.main()
