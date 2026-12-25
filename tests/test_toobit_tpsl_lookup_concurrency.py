import asyncio
import unittest

from app.toobit_live_adapter import _attach_tpsl_execution_order_ids


class FakeAlgoClient:
    def __init__(self):
        self.active = 0
        self.max_active = 0
        self.calls = []

    async def get_algo_execution_order(self, *, order_id):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.calls.append(order_id)
        try:
            await asyncio.sleep(0.03)
            index = int(order_id)
            return {"data": {
                "orderId": order_id,
                "type": "STOP",
                "symbol": "BTC-SWAP-USDT",
                "side": "SELL",
                "orderType": "STOP_LONG_LOSS",
                "executedOrderId": str(index + 1000),
                "status": "FILLED",
            }}
        finally:
            self.active -= 1


class ToobitTpslLookupConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_lookup_is_bounded_and_resolves_all_exact_records(self):
        client = FakeAlgoClient()
        records = [
            {
                "order_id": str(index),
                "symbol": "BTC-SWAP-USDT",
                "position_side": "LONG",
                "stop_order_type": "STOP_LOSS",
            }
            for index in range(1, 13)
        ]
        rows, errors = await _attach_tpsl_execution_order_ids(
            client, records, request_spacing_seconds=0.005, max_concurrency=3,
        )
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), len(records))
        self.assertLessEqual(client.max_active, 3)
        self.assertEqual(len(client.calls), len(records))
        self.assertEqual(
            {row["executedOrderId"] for row in rows},
            {str(index + 1000) for index in range(1, 13)},
        )

    async def test_invalid_concurrency_is_rejected(self):
        with self.assertRaises(ValueError):
            await _attach_tpsl_execution_order_ids(
                FakeAlgoClient(), [], max_concurrency=9,
            )


if __name__ == "__main__":
    unittest.main()
