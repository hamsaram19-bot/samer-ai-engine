import re
import unittest

import httpx

from app.toobit_v2_order_client import LiveMutationDisabled, ToobitV2OrderClient


class ToobitV2OrderClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_mutations_are_disabled_by_default(self):
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json={"code": 0, "data": {}})
        )
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaises(LiveMutationDisabled):
                await client.create_order({
                    "category": "USDT", "symbol": "BTC-SWAP-USDT",
                    "newClientOrderId": "samer-test-1",
                })
            with self.assertRaises(LiveMutationDisabled):
                await client.cancel_order(
                    symbol="BTC-SWAP-USDT", orig_client_order_id="samer-test-1"
                )

    async def test_create_order_posts_exact_json_once_and_does_not_retry(self):
        seen = []

        def handler(request):
            seen.append(request)
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/api/v2/futures/order")
            self.assertEqual(request.headers["X-BB-APIKEY"], "key")
            self.assertEqual(
                request.content,
                b'{"category":"USDT","symbol":"BTC-SWAP-USDT","side":"BUY",'
                b'"positionSide":"LONG","slTriggerBy":"MARK_PRICE","stopLoss":"64000",'
                b'"newClientOrderId":"samer-test-2","quantity":"1"}',
            )
            self.assertRegex(str(request.url), r"signature=[0-9a-f]{64}$")
            return httpx.Response(200, json={"code": 0, "orderId": "fake-123"})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            result = await client.create_order({
                "category": "USDT", "symbol": "BTC-SWAP-USDT", "side": "BUY",
                "positionSide": "LONG", "slTriggerBy": "MARK_PRICE", "stopLoss": "64000",
                "newClientOrderId": "samer-test-2", "quantity": "1",
            })
            self.assertEqual(result["orderId"], "fake-123")
        self.assertEqual(len(seen), 1)

    async def test_read_and_cancel_use_client_order_id_and_signed_query(self):
        seen = []

        def handler(request):
            seen.append(request)
            self.assertIn("origClientOrderId=samer-test-3", str(request.url))
            self.assertRegex(str(request.url), r"signature=[0-9a-f]{64}$")
            return httpx.Response(200, json={"code": 0, "data": {"status": "NEW"}})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            await client.get_order(
                symbol="BTC-SWAP-USDT", orig_client_order_id="samer-test-3"
            )
            await client.cancel_order(
                symbol="BTC-SWAP-USDT", orig_client_order_id="samer-test-3"
            )
        self.assertEqual([request.method for request in seen], ["GET", "DELETE"])

    async def test_rejects_non_object_exchange_response(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=[]))
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaisesRegex(Exception, "toobit_unexpected_response_shape"):
                await client.get_order(
                    symbol="BTC-SWAP-USDT", orig_client_order_id="samer-test-4"
                )


if __name__ == "__main__":
    unittest.main()
