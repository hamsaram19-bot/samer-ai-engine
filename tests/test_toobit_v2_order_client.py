import hashlib
import hmac
import json
import re
# Read-only API contract tests for the paginated open-algo snapshot.
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx

from app.toobit_v2_order_client import LiveMutationDisabled, ToobitV2OrderClient, ToobitV2OrderError
from app.toobit_live_adapter import adaptive_profit_protection_enabled


class ToobitV2OrderClientTests(unittest.IsolatedAsyncioTestCase):
    def test_adaptive_profit_protection_must_be_enabled_for_live_entries(self):
        with patch.dict("os.environ", {"SAMER_TOOBIT_ADAPTIVE_PROFIT_PROTECTION_ENABLED": "false"}):
            self.assertFalse(adaptive_profit_protection_enabled())
        with patch.dict("os.environ", {"SAMER_TOOBIT_ADAPTIVE_PROFIT_PROTECTION_ENABLED": "true"}):
            self.assertTrue(adaptive_profit_protection_enabled())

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
            with self.assertRaises(LiveMutationDisabled):
                await client.create_close_order_v1(
                    symbol="BTC-SWAP-USDT", position_side="LONG",
                    quantity="1", new_client_order_id="samer-close-1",
                )

    async def test_history_orders_paginates_by_exclusive_order_id(self):
        requests = []
        anchor = {
            "orderId": "300", "clientOrderId": "cid-3", "symbol": "BTC-SWAP-USDT",
            "time": "1700000000900", "status": "FILLED", "executedQty": "1",
        }
        pages = [
            [dict(anchor)],
            [
                dict(anchor),
                {"orderId": "200", "clientOrderId": "cid-2", "symbol": "BTC-SWAP-USDT",
                 "time": "1700000000800", "status": "CANCELED", "executedQty": "0"},
            ],
            [
                {"orderId": "100", "clientOrderId": "cid-1", "symbol": "BTC-SWAP-USDT",
                 "time": "1700000000700", "status": "FILLED", "executedQty": "2"},
            ],
        ]

        def handler(request):
            requests.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v1/futures/historyOrders")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            self.assertEqual(query["startTime"], ["1700000000000"])
            self.assertEqual(query["endTime"], ["1700000001000"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertIn("timestamp", query)
            if len(requests) == 1:
                self.assertEqual(query["limit"], ["1"])
                self.assertNotIn("orderId", query)
            elif len(requests) == 2:
                self.assertEqual(query["limit"], ["2"])
                self.assertEqual(query["orderId"], ["301"])
            else:
                self.assertEqual(query["limit"], ["2"])
                self.assertEqual(query["orderId"], ["200"])
            return httpx.Response(200, json={"code": 200, "data": pages[len(requests) - 1]})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.list_history_orders(
                symbol="BTC-SWAP-USDT", start_time_ms=1700000000000,
                end_time_ms=1700000001000, page_size=2, max_pages=3,
            )
        self.assertEqual([row["orderId"] for row in result["data"]], ["300", "200", "100"])
        self.assertEqual(result["source"], "V1_HISTORY_ORDERS_PAGED")
        self.assertEqual(len(requests), 3)


    async def test_v1_close_order_lookup_uses_client_id(self):
        def handler(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v1/futures/order")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            self.assertEqual(query["origClientOrderId"], ["samer-close-1"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertIn("timestamp", query)
            self.assertRegex(query["signature"][0], r"^[0-9a-f]{64}$")
            return httpx.Response(200, json={
                "code": 200,
                "data": {"symbol": "BTC-SWAP-USDT", "orderId": "123",
                         "clientOrderId": "samer-close-1", "status": "FILLED",
                         "executedQty": "0.25"},
            })
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_close_order_v1(
                symbol="BTC-SWAP-USDT", orig_client_order_id="samer-close-1",
            )
        self.assertEqual(result["data"]["orderId"], "123")

    async def test_v1_close_order_cancel_is_disabled_by_default(self):
        seen = []
        transport = httpx.MockTransport(lambda request: seen.append(request))
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaisesRegex(LiveMutationDisabled, "partial_close_cancellation_disabled"):
                await client.cancel_close_order_v1(
                    symbol="BTC-SWAP-USDT", orig_client_order_id="samer-close-1",
                )
        self.assertEqual(seen, [])

    async def test_v1_close_order_cancel_uses_signed_delete(self):
        def handler(request):
            self.assertEqual(request.method, "DELETE")
            self.assertEqual(request.url.path, "/api/v1/futures/order")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            self.assertEqual(query["origClientOrderId"], ["samer-close-1"])
            self.assertEqual(query["category"], ["USDT"])
            unsigned = request.url.query.decode("ascii").split("&signature=", 1)[0]
            expected = hmac.new(b"secret", unsigned.encode("ascii"), hashlib.sha256).hexdigest()
            self.assertEqual(query["signature"][0], expected)
            return httpx.Response(200, json={"code": 200, "data": {"status": "CANCELLED"}})
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http, mutations_enabled=True)
            result = await client.cancel_close_order_v1(
                symbol="BTC-SWAP-USDT", orig_client_order_id="samer-close-1",
            )
        self.assertEqual(result["data"]["status"], "CANCELLED")

    async def test_v1_partial_close_uses_explicit_close_side_and_signed_market_contract(self):
        requests = []

        def handler(request):
            requests.append(request)
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/api/v1/futures/order")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            self.assertEqual(query["side"], ["SELL_CLOSE"])
            # Toobit V1 market execution is represented by type=LIMIT
            # together with priceType=MARKET on this endpoint.
            self.assertEqual(query["type"], ["LIMIT"])
            self.assertEqual(query["quantity"], ["1.25"])
            self.assertEqual(query["priceType"], ["MARKET"])
            self.assertEqual(query["newClientOrderId"], ["samer-close-1"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertIn("timestamp", query)
            self.assertIn("recvWindow", query)
            unsigned = request.url.query.decode("ascii").split("&signature=", 1)[0]
            expected = hmac.new(b"secret", unsigned.encode("ascii"), hashlib.sha256).hexdigest()
            self.assertEqual(query["signature"][0], expected)
            return httpx.Response(200, json={
                "code": 200, "data": {"orderId": "123", "clientOrderId": "samer-close-1"}
            })

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http, mutations_enabled=True)
            result = await client.create_close_order_v1(
                symbol="BTC-SWAP-USDT", position_side="LONG",
                quantity="1.25", new_client_order_id="samer-close-1",
            )
        self.assertEqual(result["data"]["orderId"], "123")
        self.assertEqual(len(requests), 1)

    async def test_v1_partial_close_maps_short_to_buy_close(self):
        def handler(request):
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["side"], ["BUY_CLOSE"])
            self.assertEqual(query["priceType"], ["MARKET"])
            return httpx.Response(200, json={"code": 200, "data": {"orderId": "456"}})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http, mutations_enabled=True)
            result = await client.create_close_order_v1(
                symbol="ETH-SWAP-USDT", position_side="SHORT",
                quantity="2", new_client_order_id="samer-close-2",
            )
        self.assertEqual(result["data"]["orderId"], "456")

    async def test_v1_partial_close_rejects_invalid_quantity_and_side_before_io(self):
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(200, json={"code": 200, "data": {"orderId": "1"}})
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http, mutations_enabled=True)
            for kwargs in (
                {"symbol": "BTC-SWAP-USDT", "position_side": "BOTH", "quantity": "1", "new_client_order_id": "x"},
                {"symbol": "BTC-SWAP-USDT", "position_side": "LONG", "quantity": "0", "new_client_order_id": "x"},
                {"symbol": "BTC-SWAP-USDT", "position_side": "LONG", "quantity": "-1", "new_client_order_id": "x"},
                {"symbol": "BTC-SWAP-USDT", "position_side": "LONG", "quantity": "NaN", "new_client_order_id": "x"},
                {"symbol": "BTC-SWAP-USDT", "position_side": "LONG", "quantity": "1", "new_client_order_id": "bad id"},
            ):
                with self.assertRaises(ValueError):
                    await client.create_close_order_v1(**kwargs)
        self.assertEqual(calls, [])

    async def test_v1_partial_close_transport_error_is_not_retried(self):
        calls = []
        def handler(request):
            calls.append(request)
            raise httpx.ConnectError("simulated timeout", request=request)
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http, mutations_enabled=True)
            with self.assertRaisesRegex(ToobitV2OrderError, "submission_state_unknown"):
                await client.create_close_order_v1(
                    symbol="BTC-SWAP-USDT", position_side="LONG",
                    quantity="1", new_client_order_id="samer-close-3",
                )
        self.assertEqual(len(calls), 1)

    async def test_list_open_orders_uses_v1_and_normalizes_opening_sides(self):
        seen = []

        def handler(request):
            seen.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v1/futures/openOrders")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            self.assertEqual(query["limit"], ["1000"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertIn("timestamp", query)
            self.assertIn("recvWindow", query)
            self.assertRegex(query["signature"][0], r"^[0-9a-f]{64}$")
            return httpx.Response(200, json=[
                {"symbol": "BTC-SWAP-USDT", "side": "BUY_OPEN", "status": "NEW"},
                {"symbol": "BTC-SWAP-USDT", "side": "SELL_OPEN", "status": "NEW"},
                {"symbol": "BTC-SWAP-USDT", "side": "BUY_CLOSE", "status": "NEW"},
            ])

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.list_open_orders(symbol="BTC-SWAP-USDT")
        self.assertEqual(
            [(row["side"], row["positionSide"]) for row in result["data"]],
            [("BUY", "LONG"), ("SELL", "SHORT"), ("BUY", "SHORT")],
        )
        self.assertEqual(len(seen), 1)

    async def test_list_open_algo_orders_uses_v2_tpsl_and_returns_auditable_fields(self):
        seen = []

        def handler(request):
            seen.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v2/futures/open-algo-orders")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["stopCategory"], ["STOP_PROFIT_LOSS"])
            self.assertEqual(query["limit"], ["20"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            self.assertIn("timestamp", query)
            self.assertIn("recvWindow", query)
            self.assertRegex(query["signature"][0], r"^[0-9a-f]{64}$")
            unsigned = request.url.query.decode("ascii").split("&signature=", 1)[0]
            expected = hmac.new(b"secret", unsigned.encode("ascii"), hashlib.sha256).hexdigest()
            self.assertEqual(query["signature"][0], expected)
            return httpx.Response(200, json={"code": 200, "data": [
                {
                    "symbol": "BTC-SWAP-USDT", "type": "STOP_PROFIT_LOSS_MARKET",
                    "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
                    "side": "SELL", "positionSide": "LONG", "status": "ORDER_NEW",
                    "origQty": "1", "stopPrice": "90000", "triggerBy": "MARK_PRICE",
                    "orderId": "10",
                },
                {
                    "symbol": "ETH-SWAP-USDT", "type": "STOP_PROFIT_LOSS_MARKET",
                    "stopOrderType": "TAKE_PROFIT", "stopType": "FIXED_STOP",
                    "side": "BUY", "positionSide": "SHORT", "status": "ORDER_NEW",
                    "origQty": "2", "stopPrice": "4000", "triggerBy": "CONTRACT_PRICE",
                    "orderId": "20",
                },
            ]})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.list_open_algo_orders(symbol="BTC-SWAP-USDT")
        self.assertEqual(result["source"], "V2_OPEN_ALGO_ORDERS_PAGED")
        self.assertEqual(len(result["data"]), 1)
        self.assertEqual(result["data"][0]["positionSide"], "LONG")
        self.assertEqual(result["data"][0]["side"], "SELL")
        self.assertEqual(result["data"][0]["stopOrderType"], "STOP_LOSS")
        self.assertEqual(result["data"][0]["status"], "ORDER_NEW")
        self.assertEqual(len(seen), 1)

    async def test_list_open_algo_orders_fails_closed_when_v2_page_limit_is_saturated(self):
        def handler(request):
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(request.url.path, "/api/v2/futures/open-algo-orders")
            self.assertEqual(query["stopCategory"], ["STOP_PROFIT_LOSS"])
            self.assertEqual(query["limit"], ["2"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            rows = [
                {"orderId": str(i + 1), "symbol": "BTC-SWAP-USDT"}
                for i in range(2)
            ]
            return httpx.Response(200, json={"code": 200, "data": rows})
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaisesRegex(Exception, "page_limit_reached"):
                await client.list_open_algo_orders_all(
                    symbol="BTC-SWAP-USDT", page_size=2, max_pages=1
                )

    async def test_open_algo_orders_falls_back_to_documented_v1_tpsl_read_on_v2_1130(self):
        seen = []

        def handler(request):
            seen.append(request)
            query = parse_qs(request.url.query.decode("ascii"))
            if request.url.path == "/api/v2/futures/open-algo-orders":
                self.assertEqual(query["stopCategory"], ["STOP_PROFIT_LOSS"])
                return httpx.Response(400, json={
                    "code": -1130, "msg": "invalid parameter",
                })
            self.assertEqual(request.url.path, "/api/v1/futures/openOrders")
            self.assertEqual(query["type"], ["STOP_PROFIT_LOSS"])
            self.assertEqual(query["limit"], ["1000"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            return httpx.Response(200, json=[{
                "symbol": "BTC-SWAP-USDT",
                "orderType": "STOP_LONG_LOSS",
                "side": "SELL_CLOSE",
                "positionSide": "LONG",
                "status": "ORDER_NEW",
                "stopType": "FIXED_STOP",
                "stopPrice": "90000",
                "triggerBy": "MARK_PRICE",
                "orderId": "12345",
            }])

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.list_open_algo_orders_all(symbol="BTC-SWAP-USDT")
        self.assertEqual(result["source"], "V1_OPEN_TPSL_ORDERS_PAGED_FALLBACK")
        self.assertEqual(len(result["data"]), 1)
        self.assertEqual(result["data"][0]["stopOrderType"], "STOP_LOSS")
        self.assertEqual(result["data"][0]["positionSide"], "LONG")
        self.assertEqual(result["data"][0]["side"], "SELL")
        self.assertEqual(len(seen), 2)

    async def test_v1_tpsl_fallback_paginates_all_open_orders_by_order_id(self):
        calls = []

        def handler(request):
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(request.url.path, "/api/v1/futures/openOrders")
            self.assertEqual(query["type"], ["STOP_PROFIT_LOSS"])
            self.assertEqual(query["limit"], ["1000"])
            self.assertEqual(query["category"], ["USDT"])
            if len(calls) == 0:
                self.assertNotIn("orderId", query)
                page = [{
                    "orderId": str(2000 - i),
                    "symbol": "BTC-SWAP-USDT",
                    "orderType": "STOP_LONG_LOSS",
                    "side": "SELL_CLOSE",
                    "status": "ORDER_NEW",
                    "origQty": "0",
                    "stopPrice": "90000",
                } for i in range(1000)]
            else:
                self.assertEqual(query["orderId"], ["1001"])
                page = [{
                    "orderId": "1000",
                    "symbol": "ETH-SWAP-USDT",
                    "orderType": "STOP_SHORT_PROFIT",
                    "side": "BUY_CLOSE",
                    "status": "ORDER_NEW",
                    "origQty": "0",
                    "stopPrice": "4000",
                }]
            calls.append(query)
            return httpx.Response(200, json=page)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client._list_open_tpsl_orders_v1(normalized=None)
        self.assertEqual(len(result["data"]), 1001)
        self.assertEqual(result["source"], "V1_OPEN_TPSL_ORDERS_PAGED_FALLBACK")
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["data"][-1]["positionSide"], "SHORT")
        self.assertEqual(result["data"][-1]["stopOrderType"], "TAKE_PROFIT")

    async def test_get_algo_execution_order_reads_v1_executed_order_id(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={
                "time": "1767952800000", "orderId": "12345",
                "executedOrderId": "67890", "type": "STOP_PROFIT_LOSS",
                "symbol": "BTC-SWAP-USDT", "side": "SELL_CLOSE",
                "status": "ORDER_FILLED", "orderType": "STOP_LONG_LOSS",
            })

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://api.toobit.com"
        ) as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_algo_execution_order(order_id="12345")

        self.assertEqual(result["data"]["executedOrderId"], "67890")
        self.assertEqual(requests[0].url.path, "/api/v1/futures/order")
        self.assertEqual(requests[0].url.params["orderId"], "12345")
        self.assertEqual(requests[0].url.params["type"], "STOP")
        self.assertEqual(requests[0].url.params["category"], "USDT")

    async def test_get_algo_execution_order_rejects_mismatched_algo_identity(self):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={
                "time": "1767952800000", "orderId": "99999",
                "executedOrderId": "67890", "type": "STOP_PROFIT_LOSS",
            })),
            base_url="https://api.toobit.com",
        ) as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaisesRegex(ToobitV2OrderError, "identity_mismatch"):
                await client.get_algo_execution_order(order_id="12345")

    async def test_get_algo_order_queries_exact_exchange_id_read_only(self):
        def handler(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v2/futures/algo-order")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["orderId"], ["12345"])
            self.assertEqual(query["category"], ["USDT"])
            return httpx.Response(200, json={"code": 200, "data": {"orderId": "12345", "status": "ORDER_NEW"}})
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_algo_order(order_id="12345")
        self.assertEqual(result["data"]["status"], "ORDER_NEW")

    async def test_v2_algo_cancel_requires_mutation_opt_in(self):
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json={
                "code": 200, "data": {"orderId": "12345", "status": "ORDER_CANCELED"}
            })
        )
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaises(LiveMutationDisabled):
                await client.cancel_algo_order_v2(order_id="12345")

    async def test_v2_algo_cancel_uses_exact_signed_delete_and_verifies_identity(self):
        def handler(request):
            self.assertEqual(request.method, "DELETE")
            self.assertEqual(request.url.path, "/api/v2/futures/algo-order")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["orderId"], ["12345"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertIn("timestamp", query)
            self.assertIn("signature", query)
            return httpx.Response(200, json={
                "code": 200, "data": {
                    "orderId": "12345", "status": "ORDER_CANCELED",
                    "type": "STOP_PROFIT_LOSS",
                }
            })
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            result = await client.cancel_algo_order_v2(order_id="12345")
        self.assertEqual(result["data"]["status"], "ORDER_CANCELED")

    async def test_v2_algo_cancel_rejects_mismatched_or_nonterminal_response(self):
        for response_data, expected_error in (
            ({"orderId": "99999", "status": "ORDER_CANCELED"}, "identity_mismatch"),
            ({"orderId": "12345", "status": "ORDER_NEW"}, "not_confirmed"),
        ):
            transport = httpx.MockTransport(
                lambda request, data=response_data: httpx.Response(
                    200, json={"code": 200, "data": data}
                )
            )
            async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
                client = ToobitV2OrderClient(
                    "key", "secret", http_client=http, mutations_enabled=True
                )
                with self.assertRaisesRegex(ToobitV2OrderError, expected_error):
                    await client.cancel_algo_order_v2(order_id="12345")

    async def test_v2_algo_cancel_does_not_retry_ambiguous_transport(self):
        calls = []
        def handler(request):
            calls.append(request)
            raise httpx.ReadTimeout("timeout")
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            with self.assertRaisesRegex(ToobitV2OrderError, "state_unknown"):
                await client.cancel_algo_order_v2(order_id="12345")
        self.assertEqual(len(calls), 1)

    async def test_open_algo_orders_paginates_v2_and_filters_symbol_locally(self):
        calls = []
        def row(order_id, symbol):
            return {
                "orderId": order_id, "symbol": symbol,
                "type": "STOP_PROFIT_LOSS_MARKET", "stopOrderType": "STOP_LOSS",
                "stopType": "FIXED_STOP", "side": "SELL", "positionSide": "LONG",
                "status": "ORDER_NEW", "origQty": "1", "stopPrice": "90000",
                "triggerBy": "MARK_PRICE",
            }
        def handler(request):
            calls.append(parse_qs(request.url.query.decode("ascii")))
            query = calls[-1]
            self.assertEqual(request.url.path, "/api/v2/futures/open-algo-orders")
            self.assertEqual(query["stopCategory"], ["STOP_PROFIT_LOSS"])
            self.assertEqual(query["limit"], ["2"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            if len(calls) == 1:
                rows = [row("10", "BTC-SWAP-USDT"), row("20", "ETH-SWAP-USDT")]
            else:
                self.assertEqual(query["orderId"], ["20"])
                rows = [row("30", "BTC-SWAP-USDT")]
            return httpx.Response(200, json={"code": 200, "data": rows})
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.list_open_algo_orders_all(symbol="BTC-SWAP-USDT", page_size=2)
        self.assertEqual([row["orderId"] for row in result["data"]], ["10", "30"])
        self.assertEqual(result["source"], "V2_OPEN_ALGO_ORDERS_PAGED")
        self.assertEqual(len(calls), 2)

    async def test_history_algo_orders_paginates_with_explicit_time_window(self):
        calls = []
        def handler(request):
            calls.append(parse_qs(request.url.query.decode('ascii')))
            query = calls[-1]
            self.assertEqual(query["stopCategory"], ["STOP_PROFIT_LOSS"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertEqual(query["startTime"], ["1000"])
            self.assertEqual(query["endTime"], ["2000"])
            if len(calls) == 1:
                rows = [{"orderId": "10", "symbol": "BTC-SWAP-USDT"}, {"orderId": "20", "symbol": "BTC-SWAP-USDT"}]
            else:
                self.assertEqual(query["orderId"], ["20"])
                rows = [{"orderId": "30", "symbol": "BTC-SWAP-USDT"}]
            return httpx.Response(200, json={"code": 200, "data": rows})
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.list_history_algo_orders(
                symbol="BTC-SWAP-USDT", start_time_ms=1000, end_time_ms=2000, page_size=2
            )
        self.assertEqual([row["orderId"] for row in result["data"]], ["10", "20", "30"])
        self.assertEqual(len(calls), 2)

    async def test_set_trading_stop_uses_documented_v1_endpoint_and_signed_query(self):
        seen = []

        def handler(request):
            seen.append(request)
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/api/v1/futures/position/trading-stop")
            self.assertEqual(request.content, b"")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            self.assertEqual(query["side"], ["LONG"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertEqual(query["stopLoss"], ["90000"])
            self.assertEqual(query["takeProfit"], ["110000"])
            self.assertEqual(query["slSize"], ["2"])
            self.assertEqual(query["tpSize"], ["2"])
            self.assertEqual(query["slTriggerBy"], ["MARK_PRICE"])
            self.assertEqual(query["tpTriggerBy"], ["CONTRACT_PRICE"])
            self.assertIn("timestamp", query)
            self.assertIn("recvWindow", query)
            unsigned = request.url.query.decode("ascii").split("&signature=", 1)[0]
            expected = hmac.new(b"secret", unsigned.encode("ascii"), hashlib.sha256).hexdigest()
            self.assertEqual(query["signature"][0], expected)
            return httpx.Response(200, json={"code": 200, "msg": "success"})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http, mutations_enabled=True)
            result = await client.set_trading_stop(
                symbol="BTC-SWAP-USDT", side="LONG",
                stop_loss="90000", take_profit="110000",
                sl_size="2", tp_size="2",
                sl_trigger_by="MARK_PRICE", tp_trigger_by="CONTRACT_PRICE",
            )
        self.assertEqual(result["code"], 200)
        self.assertEqual(len(seen), 1)

    async def test_set_trading_stop_is_blocked_without_mutation_opt_in(self):
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json={"code": 200})
        )
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaises(LiveMutationDisabled):
                await client.set_trading_stop(
                    symbol="BTC-SWAP-USDT", side="LONG", stop_loss="90000"
                )

    async def test_get_user_trades_reads_signed_v1_page_with_cursor(self):
        seen = []

        def handler(request):
            seen.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v1/futures/userTrades")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            self.assertEqual(query["startTime"], ["1000"])
            self.assertEqual(query["endTime"], ["2000"])
            self.assertEqual(query["limit"], ["1000"])
            self.assertEqual(query["fromId"], ["12345"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertIn("timestamp", query)
            self.assertIn("recvWindow", query)
            self.assertRegex(query["signature"][0], r"^[0-9a-f]{64}$")
            return httpx.Response(200, json=[{
                "id": "12344", "orderId": "entry-1",
                "symbol": "BTC-SWAP-USDT", "side": "BUY_OPEN",
                "qty": "1", "price": "100", "time": "1500",
                "commissionAsset": "USDT", "commission": "0.01",
                "makerRebate": "0", "realizedPnl": "0",
            }])

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_user_trades(
                symbol="BTC-SWAP-USDT", start_time_ms=1000,
                end_time_ms=2000, limit=1000, from_id="12345",
            )
        self.assertEqual(result["data"][0]["id"], "12344")
        self.assertEqual(len(seen), 1)

    async def test_get_user_trades_rejects_invalid_pagination_before_io(self):
        seen = []
        transport = httpx.MockTransport(lambda request: seen.append(request))
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaisesRegex(ValueError, "invalid_trade_history_time_range"):
                await client.get_user_trades(
                    symbol="BTC-SWAP-USDT", start_time_ms=2000,
                    end_time_ms=1000,
                )
            with self.assertRaisesRegex(ValueError, "invalid_trade_history_cursor"):
                await client.get_user_trades(
                    symbol="BTC-SWAP-USDT", start_time_ms=1000,
                    end_time_ms=2000, from_id="not-a-cursor",
                )
        self.assertEqual(seen, [])

    async def test_get_futures_balance_flow_reads_signed_symbol_scoped_page(self):
        seen = []

        def handler(request):
            seen.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v1/futures/balanceFlow")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            self.assertEqual(query["startTime"], ["1000"])
            self.assertEqual(query["endTime"], ["2000"])
            self.assertEqual(query["limit"], ["1000"])
            self.assertEqual(query["fromId"], ["900"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertNotIn("flowType", query)
            self.assertIn("timestamp", query)
            self.assertRegex(query["signature"][0], r"^[0-9a-f]{64}$")
            return httpx.Response(200, json=[{
                "id": "899", "symbol": "BTC-SWAP-USDT", "coin": "USDT",
                "flowType": "FUNDING_SETTLEMENT", "change": "-0.1",
                "created": "1500",
            }])

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_futures_balance_flow(
                symbol="BTC-SWAP-USDT", start_time_ms=1000,
                end_time_ms=2000, limit=1000, from_id="900",
            )
        self.assertEqual(result["data"][0]["flowType"], "FUNDING_SETTLEMENT")
        self.assertEqual(len(seen), 1)

    async def test_get_futures_balance_flow_reads_account_wide_page_without_symbol(self):
        seen = []

        def handler(request):
            seen.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v1/futures/balanceFlow")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertNotIn("symbol", query)
            self.assertEqual(query["startTime"], ["1000"])
            self.assertEqual(query["endTime"], ["2000"])
            self.assertEqual(query["limit"], ["1000"])
            self.assertEqual(query["category"], ["USDT"])
            return httpx.Response(200, json=[{
                "id": "123", "symbol": "BTC-SWAP-USDT",
                "symbolId": "BTC-SWAP-USDT", "coin": "USDT",
                "flowType": "FUNDING_SETTLEMENT", "change": "-0.01",
                "created": "1500",
            }])

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_futures_balance_flow(
                start_time_ms=1000, end_time_ms=2000, limit=1000,
            )
        self.assertEqual(result["data"][0]["id"], "123")
        self.assertEqual(len(seen), 1)

    async def test_get_futures_balance_flow_rejects_invalid_cursor_before_io(self):
        seen = []
        transport = httpx.MockTransport(lambda request: seen.append(request))
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaisesRegex(ValueError, "invalid_balance_flow_cursor"):
                await client.get_futures_balance_flow(
                    symbol="BTC-SWAP-USDT", start_time_ms=1000,
                    end_time_ms=2000, from_id="bad",
                )
        self.assertEqual(seen, [])

    async def test_get_funding_flows_reads_signed_v2_futures_settlements(self):
        seen = []

        def handler(request):
            seen.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v2/account/balance-flow")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["accountType"], ["FUTURES"])
            self.assertEqual(query["coin"], ["USDT"])
            self.assertEqual(query["flowType"], ["FUNDING_SETTLEMENT"])
            self.assertEqual(query["startTime"], ["1000"])
            self.assertEqual(query["endTime"], ["2000"])
            self.assertEqual(query["limit"], ["1000"])
            self.assertEqual(query["fromId"], ["900"])
            self.assertIn("timestamp", query)
            self.assertIn("recvWindow", query)
            unsigned = request.url.query.decode("ascii").split("&signature=", 1)[0]
            expected = hmac.new(b"secret", unsigned.encode("ascii"), hashlib.sha256).hexdigest()
            self.assertEqual(query["signature"][0], expected)
            return httpx.Response(200, json={"code": 200, "data": [{
                "id": "899", "accountType": "FUTURES", "coin": "USDT",
                "symbol": "BTC-SWAP-USDT", "flowType": "FUNDING_SETTLEMENT",
                "change": "-0.1", "created": "1500",
            }]})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_funding_flows(
                start_time_ms=1000, end_time_ms=2000,
                limit=1000, from_id="900",
            )
        self.assertEqual(result["data"][0]["flowType"], "FUNDING_SETTLEMENT")
        self.assertEqual(len(seen), 1)

    async def test_get_funding_flows_rejects_invalid_cursor_before_io(self):
        seen = []
        transport = httpx.MockTransport(lambda request: seen.append(request))
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaisesRegex(ValueError, "invalid_funding_flow_cursor"):
                await client.get_funding_flows(
                    start_time_ms=1000, end_time_ms=2000, from_id="bad",
                )
        self.assertEqual(seen, [])

    async def test_get_commission_rate_reads_signed_v1_fee_schedule(self):
        seen = []

        def handler(request):
            seen.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v1/futures/commissionRate")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            self.assertNotIn("category", query)
            self.assertIn("timestamp", query)
            self.assertRegex(query["signature"][0], r"^[0-9a-f]{64}$")
            return httpx.Response(200, json={
                "openMakerFee": "0.000006", "openTakerFee": "0.0001",
                "closeMakerFee": "0.0002", "closeTakerFee": "0.0004",
            })

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_commission_rate(symbol="BTC-SWAP-USDT")
        self.assertEqual(result["data"]["closeTakerFee"], "0.0004")
        self.assertEqual(len(seen), 1)

    async def test_get_commission_rate_rejects_invalid_fee_rate(self):
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json={
                "openMakerFee": "0", "openTakerFee": "1.5",
                "closeMakerFee": "0", "closeTakerFee": "0.1",
            })
        )
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaisesRegex(ToobitV2OrderError, "out_of_range"):
                await client.get_commission_rate(symbol="BTC-SWAP-USDT")

    async def test_get_positions_reads_signed_v1_position_and_available_quantity(self):
        seen = []

        def handler(request):
            seen.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v1/futures/positions")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            self.assertEqual(query["side"], ["LONG"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertIn("timestamp", query)
            self.assertIn("recvWindow", query)
            self.assertRegex(query["signature"][0], r"^[0-9a-f]{64}$")
            return httpx.Response(200, json=[{
                "symbol": "BTC-SWAP-USDT", "side": "LONG",
                "position": "0.01", "available": "0.01",
            }])

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_positions(symbol="BTC-SWAP-USDT", side="LONG")
        self.assertEqual(result["data"][0]["position"], "0.01")
        self.assertEqual(result["data"][0]["available"], "0.01")
        self.assertEqual(len(seen), 1)

    async def test_get_symbol_leverage_accepts_toobit_v1_array_response(self):
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json=[
                {"symbolId": "BTC-SWAP-USDT", "leverage": "3", "marginType": "CROSS"}
            ])
        )
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_symbol_leverage(symbol="BTC-SWAP-USDT")
        self.assertEqual(result["data"][0]["leverage"], "3")

    async def test_set_symbol_leverage_posts_signed_v1_form_without_application_cap(self):
        seen = []

        def handler(request):
            seen.append(request)
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/api/v1/futures/leverage")
            self.assertEqual(request.url.query, b"")
            form = parse_qs(request.content.decode("ascii"))
            self.assertEqual(form["symbol"], ["BTC-SWAP-USDT"])
            self.assertEqual(form["leverage"], ["5"])
            self.assertNotIn("category", form)
            self.assertNotIn("recvWindow", form)
            self.assertIn("timestamp", form)
            self.assertRegex(form["signature"][0], r"^[0-9a-f]{64}$")
            self.assertEqual(request.headers["Content-Type"], "application/x-www-form-urlencoded")
            return httpx.Response(200, json={"code": 200, "data": {"symbolId": "BTC-SWAP-USDT", "leverage": 3}})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http, mutations_enabled=True)
            result = await client.set_symbol_leverage(symbol="BTC-SWAP-USDT", leverage="5")
            self.assertEqual(result["data"]["leverage"], 3)
            with self.assertRaisesRegex(ValueError, "leverage_must_be_a_positive_integer"):
                await client.set_symbol_leverage(symbol="BTC-SWAP-USDT", leverage="5.5")
        self.assertEqual(len(seen), 1)

    async def test_set_symbol_leverage_is_disabled_by_default(self):
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json={"code": 200, "data": {"leverage": 3}})
        )
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaises(LiveMutationDisabled):
                await client.set_symbol_leverage(symbol="BTC-SWAP-USDT", leverage="3")

    async def test_create_order_posts_exact_json_once_and_does_not_retry(self):
        seen = []

        def handler(request):
            seen.append(request)
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/api/v2/futures/order")
            self.assertEqual(request.headers["X-BB-APIKEY"], "key")
            self.assertEqual(request.headers["Content-Type"], "application/json")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertIn("timestamp", query)
            self.assertEqual(query["recvWindow"], ["5000"])
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            self.assertEqual(query["side"], ["BUY"])
            self.assertEqual(query["positionSide"], ["LONG"])
            self.assertEqual(query["type"], ["MARKET"])
            self.assertEqual(query["newClientOrderId"], ["samer-test-2"])
            self.assertEqual(query["quantity"], ["1"])
            self.assertRegex(query["signature"][0], r"^[0-9a-f]{64}$")
            payload = json.loads(request.content)
            self.assertEqual(payload["symbol"], "BTC-SWAP-USDT")
            self.assertEqual(payload["side"], "BUY")
            self.assertEqual(payload["positionSide"], "LONG")
            self.assertEqual(payload["type"], "MARKET")
            self.assertEqual(payload["newClientOrderId"], "samer-test-2")
            self.assertEqual(payload["quantity"], "1")
            self.assertEqual(payload["takeProfit"], "68000")
            self.assertEqual(payload["stopLoss"], "64000")
            self.assertEqual(payload["tpTriggerBy"], "MARK_PRICE")
            self.assertEqual(payload["slTriggerBy"], "MARK_PRICE")
            self.assertNotIn("category", payload)
            unsigned_query = request.url.query.decode("ascii").split("&signature=", 1)[0]
            expected = hmac.new(
                b"secret", (unsigned_query + request.content.decode("utf-8")).encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            self.assertEqual(query["signature"][0], expected)
            return httpx.Response(200, json={"code": 0, "orderId": "fake-123"})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            result = await client.create_order({
                "category": "USDT", "symbol": "BTC-SWAP-USDT", "side": "BUY",
                "positionSide": "LONG", "type": "MARKET", "tpTriggerBy": "MARK_PRICE", "takeProfit": "68000", "slTriggerBy": "MARK_PRICE", "stopLoss": "64000",
                "newClientOrderId": "samer-test-2", "quantity": "1",
            })
            self.assertEqual(result["orderId"], "fake-123")
        self.assertEqual(len(seen), 1)

    async def test_create_order_preserves_attached_protection_fields(self):
        seen = []

        def handler(request):
            seen.append(request)
            payload = json.loads(request.content)
            self.assertEqual(payload["takeProfit"], "68000")
            self.assertEqual(payload["stopLoss"], "64000")
            self.assertEqual(payload["tpOrderType"], "MARKET")
            self.assertEqual(payload["slOrderType"], "MARKET")
            return httpx.Response(200, json={"code": 200, "data": {}})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            await client.create_order({
                "category": "USDT", "symbol": "BTC-SWAP-USDT", "side": "BUY",
                "positionSide": "LONG", "type": "MARKET",
                "newClientOrderId": "samer-test-attached-protection", "quantity": "1",
                "tpTriggerBy": "MARK_PRICE", "tpOrderType": "MARKET", "takeProfit": "68000",
                "slTriggerBy": "MARK_PRICE", "slOrderType": "MARKET", "stopLoss": "64000",
            })
        self.assertEqual(len(seen), 1)

    async def test_create_order_rejects_one_sided_attached_protection(self):
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json={"code": 200, "data": {}})
        )
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            with self.assertRaisesRegex(ValueError, "take_profit_and_stop_loss_must_be_provided_together"):
                await client.create_order({
                    "category": "USDT", "symbol": "BTC-SWAP-USDT", "side": "BUY",
                    "positionSide": "LONG", "type": "MARKET",
                    "newClientOrderId": "samer-test-one-sided", "quantity": "1",
                    "takeProfit": "68000",
                })

    async def test_create_order_rejects_missing_type_and_invalid_market_price(self):
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json={"code": 200, "data": {}})
        )
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            base = {
                "category": "USDT", "symbol": "BTC-SWAP-USDT", "side": "BUY",
                "positionSide": "LONG", "tpTriggerBy": "MARK_PRICE", "takeProfit": "68000",
                "slTriggerBy": "MARK_PRICE", "stopLoss": "64000", "newClientOrderId": "samer-test-5",
                "quantity": "1",
            }
            with self.assertRaisesRegex(ValueError, "invalid_order_type"):
                await client.create_order(base)
            with self.assertRaisesRegex(ValueError, "market_order_must_omit_price"):
                await client.create_order({**base, "type": "MARKET", "price": "64001"})
            with self.assertRaisesRegex(ValueError, "limit_order_price_required"):
                await client.create_order({**base, "type": "LIMIT"})

    async def test_create_order_rejects_invalid_position_and_quantity(self):
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json={"code": 200, "data": {}})
        )
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            base = {
                "category": "USDT", "symbol": "BTC-SWAP-USDT", "side": "BUY",
                "positionSide": "SHORT", "type": "MARKET", "tpTriggerBy": "MARK_PRICE", "takeProfit": "63000",
                "slTriggerBy": "MARK_PRICE", "stopLoss": "64000",
                "newClientOrderId": "samer-test-6", "quantity": "1",
            }
            with self.assertRaisesRegex(ValueError, "opening_side_position_mismatch"):
                await client.create_order(base)
            with self.assertRaisesRegex(ValueError, "positive_quantity_or_value_quantity_required"):
                await client.create_order({**base, "positionSide": "LONG", "quantity": "0"})

    async def test_read_and_cancel_use_client_order_id_and_signed_query(self):
        seen = []

        def handler(request):
            seen.append(request)
            self.assertIn("origClientOrderId=samer-test-3", str(request.url))
            self.assertIn("signature=", str(request.url))
            if request.method == "GET":
                self.assertNotIn("symbol=", str(request.url))
                self.assertIn("category=USDT", str(request.url))
            elif request.method == "DELETE":
                self.assertIn("symbol=BTC-SWAP-USDT", str(request.url))
                self.assertNotIn("category=", str(request.url))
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

    async def test_get_order_prefers_exchange_order_id_and_falls_back_by_order_id(self):
        seen = []

        def handler(request):
            seen.append(request)
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["orderId"], ["123456789"])
            self.assertNotIn("origClientOrderId", query)
            self.assertEqual(query["category"], ["USDT"])
            if request.url.path == "/api/v2/futures/order":
                return httpx.Response(400, json={"code": -1130, "msg": "invalid parameter"})
            self.assertEqual(request.url.path, "/api/v1/futures/order")
            self.assertNotIn("type", query)
            return httpx.Response(200, json={
                "code": 200,
                "data": {
                    "orderId": "123456789",
                    "clientOrderId": "samer-entry-lookup-1",
                    "symbol": "BTC-SWAP-USDT",
                    "status": "FILLED",
                    "executedQty": "1",
                },
            })

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_order(
                symbol="BTC-SWAP-USDT",
                orig_client_order_id="samer-entry-lookup-1",
                exchange_order_id="123456789",
            )
        self.assertEqual(result["data"]["orderId"], "123456789")
        self.assertEqual([request.url.path for request in seen], [
            "/api/v2/futures/order", "/api/v1/futures/order",
        ])

    async def test_get_order_retries_by_client_id_after_exchange_id_not_found(self):
        seen = []

        def handler(request):
            seen.append(request)
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["category"], ["USDT"])
            self.assertIn("timestamp", query)
            self.assertIn("recvWindow", query)
            self.assertRegex(query["signature"][0], r"^[0-9a-f]{64}$")
            if len(seen) <= 2:
                self.assertEqual(query["orderId"], ["123456789"])
                self.assertNotIn("origClientOrderId", query)
                if request.url.path == "/api/v2/futures/order":
                    return httpx.Response(400, json={
                        "code": -1130, "msg": "invalid parameter",
                    })
                self.assertNotIn("type", query)
                return httpx.Response(400, json={
                    "code": -2013, "msg": "order does not exist",
                })

            self.assertEqual(query["origClientOrderId"], ["samer-entry-retry-1"])
            self.assertNotIn("orderId", query)
            if request.url.path == "/api/v2/futures/order":
                return httpx.Response(400, json={
                    "code": -1130, "msg": "invalid parameter",
                })
            self.assertEqual(request.url.path, "/api/v1/futures/order")
            self.assertNotIn("type", query)
            return httpx.Response(200, json={
                "code": 200,
                "data": {
                    "orderId": "123456789",
                    "clientOrderId": "samer-entry-retry-1",
                    "symbol": "BTC-SWAP-USDT",
                    "status": "FILLED",
                    "executedQty": "1",
                },
            })

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://api.toobit.com"
        ) as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_order(
                symbol="BTC-SWAP-USDT",
                orig_client_order_id="samer-entry-retry-1",
                exchange_order_id="123456789",
            )
        self.assertEqual(result["data"]["orderId"], "123456789")
        self.assertEqual(
            [request.url.path for request in seen],
            [
                "/api/v2/futures/order", "/api/v1/futures/order",
                "/api/v2/futures/order", "/api/v1/futures/order",
            ],
        )

    async def test_get_order_does_not_retry_client_id_on_authentication_error(self):
        seen = []

        def handler(request):
            seen.append(request)
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["orderId"], ["123456789"])
            if request.url.path == "/api/v2/futures/order":
                return httpx.Response(400, json={
                    "code": -1022, "msg": "signature not valid",
                })
            return httpx.Response(400, json={
                "code": -2013, "msg": "order does not exist",
            })

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://api.toobit.com"
        ) as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaisesRegex(
                ToobitV2OrderError, "toobit_order_lookup_failed"
            ):
                await client.get_order(
                    symbol="BTC-SWAP-USDT",
                    orig_client_order_id="samer-entry-retry-2",
                    exchange_order_id="123456789",
                )
        self.assertEqual(len(seen), 2)
        self.assertTrue(all(
            "origClientOrderId" not in request.url.query.decode("ascii")
            for request in seen
        ))

    async def test_get_order_falls_back_to_documented_v1_lookup(self):
        seen = []

        def handler(request):
            seen.append(request)
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["origClientOrderId"], ["samer-fallback-1"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertIn("timestamp", query)
            self.assertIn("recvWindow", query)
            self.assertRegex(query["signature"][0], r"^[0-9a-f]{64}$")
            if request.url.path == "/api/v2/futures/order":
                return httpx.Response(400, json={"code": -1130, "msg": "invalid parameter"})
            self.assertEqual(request.url.path, "/api/v1/futures/order")
            return httpx.Response(200, json={
                "code": 200,
                "data": {
                    "orderId": "12345",
                    "clientOrderId": "samer-fallback-1",
                    "symbol": "BTC-SWAP-USDT",
                    "status": "NEW",
                    "executedQty": "0",
                },
            })

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_order(
                symbol="BTC-SWAP-USDT", orig_client_order_id="samer-fallback-1"
            )
        self.assertEqual(result["data"]["orderId"], "12345")
        self.assertEqual(
            [request.url.path for request in seen],
            ["/api/v2/futures/order", "/api/v1/futures/order"],
        )

    async def test_rejects_non_object_exchange_response(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=[]))
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaisesRegex(Exception, "toobit_unexpected_response_shape"):
                await client.get_order(
                    symbol="BTC-SWAP-USDT", orig_client_order_id="samer-test-4"
                )



    async def test_set_trading_stop_omits_existing_protection_leg(self):
        seen = []

        def handler(request):
            seen.append(request)
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/api/v1/futures/position/trading-stop")
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            self.assertEqual(query["side"], ["LONG"])
            self.assertEqual(query["stopLoss"], ["90000"])
            self.assertEqual(query["slTriggerBy"], ["MARK_PRICE"])
            self.assertNotIn("takeProfit", query)
            self.assertNotIn("tpTriggerBy", query)
            self.assertNotIn("slSize", query)
            self.assertNotIn("tpSize", query)
            return httpx.Response(200, json={"code": 200, "msg": "success"})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http, mutations_enabled=True)
            result = await client.set_trading_stop(
                symbol="BTC-SWAP-USDT", side="LONG",
                stop_loss="90000", take_profit=None,
                sl_trigger_by="MARK_PRICE",
            )
        self.assertEqual(result["code"], 200)
        self.assertEqual(len(seen), 1)


    def _valid_amend_args(self):
        return {
            "order_id": "123456789",
            "symbol": "BTC-SWAP-USDT",
            "side": "SELL",
            "position_side": "LONG",
            "stop_order_type": "STOP_LOSS",
            "quantity": "0.7",
            "stop_price": "64000",
            "trigger_by": "MARK_PRICE",
            "expected_current_stop_price": "63000",
        }

    def _valid_existing_algo(self):
        return {
            "orderId": "123456789",
            "clientOrderId": "old-stop-client",
            "symbol": "BTC-SWAP-USDT",
            "side": "SELL",
            "positionSide": "LONG",
            "stopOrderType": "STOP_LOSS",
            "stopType": "FIXED_STOP",
            "status": "ORDER_NEW",
            "type": "STOP_PROFIT_LOSS_MARKET",
            "origQty": "0.4",
            "stopPrice": "63000",
            "triggerBy": "MARK_PRICE",
        }

    def _valid_existing_v1_tpsl(self):
        return {
            "orderId": "123456789",
            "clientOrderId": "old-stop-client",
            "symbol": "BTC-SWAP-USDT",
            "orderType": "STOP_LONG_LOSS",
            "side": "SELL_CLOSE",
            "positionSide": "LONG",
            "status": "ORDER_NEW",
            "stopType": "FIXED_STOP",
            "type": "STOP_PROFIT_LOSS_MARKET",
            "origQty": "0.7",
            "stopPrice": "63000",
            "triggerBy": "MARK_PRICE",
        }

    def _amended_algo(self):
        return {
            "orderId": "123456790",
            "clientOrderId": "toobit-new-protection-id",
            "symbol": "BTC-SWAP-USDT",
            "side": "SELL",
            "positionSide": "LONG",
            "stopOrderType": "STOP_LOSS",
            "stopType": "FIXED_STOP",
            "status": "ORDER_NEW",
            "type": "STOP_PROFIT_LOSS_MARKET",
            "origQty": "0.7",
            "stopPrice": "64000",
            "triggerBy": "MARK_PRICE",
        }

    async def test_amend_fixed_tpsl_preflights_exact_order_and_signs_raw_json_body(self):
        seen = []

        def handler(request):
            seen.append(request)
            query = parse_qs(request.url.query.decode("ascii"))
            if request.method == "GET":
                self.assertEqual(request.url.path, "/api/v1/futures/openOrders")
                self.assertEqual(query["type"], ["STOP_PROFIT_LOSS"])
                self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
                self.assertEqual(query["category"], ["USDT"])
                return httpx.Response(200, json=[self._valid_existing_v1_tpsl()])
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/api/v1/futures/order/update")
            self.assertEqual(request.content, b"")
            self.assertEqual(query["orderId"], ["123456789"])
            self.assertEqual(query["type"], ["STOP_PROFIT_LOSS"])
            self.assertEqual(query["stopPrice"], ["64000"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertNotIn("quantity", query)
            self.assertNotIn("triggerBy", query)
            self.assertNotIn("executionType", query)
            signed = query.copy()
            signature = signed.pop("signature")[0]
            raw_query = request.url.query.decode("ascii").split("&signature=")[0]
            expected_signature = hmac.new(
                b"secret", raw_query.encode("utf-8"), hashlib.sha256
            ).hexdigest()
            self.assertEqual(signature, expected_signature)
            return httpx.Response(200, json={"code": 200, "data": self._amended_algo()})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            result = await client.amend_fixed_tpsl_order(**self._valid_amend_args())
        self.assertEqual(result["data"]["orderId"], "123456790")
        self.assertEqual(result["data"]["clientOrderId"], "toobit-new-protection-id")
        self.assertEqual([r.method for r in seen], ["GET", "POST"])

    async def test_amend_fixed_tpsl_can_preflight_by_exact_client_order_id(self):
        seen = []

        def handler(request):
            seen.append(request)
            query = parse_qs(request.url.query.decode("ascii"))
            if request.method == "GET":
                self.assertEqual(request.url.path, "/api/v1/futures/openOrders")
                self.assertEqual(query["type"], ["STOP_PROFIT_LOSS"])
                self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
                self.assertEqual(query["category"], ["USDT"])
                return httpx.Response(200, json=[self._valid_existing_v1_tpsl()])
            self.assertEqual(request.content, b"")
            self.assertEqual(query["orderId"], ["123456789"])
            self.assertEqual(query["type"], ["STOP_PROFIT_LOSS"])
            self.assertNotIn("origClientOrderId", query)
            signed = query.copy()
            signature = signed.pop("signature")[0]
            raw_query = request.url.query.decode("ascii").split("&signature=")[0]
            expected_signature = hmac.new(
                b"secret", raw_query.encode("utf-8"), hashlib.sha256
            ).hexdigest()
            self.assertEqual(signature, expected_signature)
            return httpx.Response(200, json={"code": 200, "data": self._amended_algo()})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            args = self._valid_amend_args()
            args["client_order_id"] = "old-stop-client"
            result = await client.amend_fixed_tpsl_order(**args)
        self.assertEqual(result["data"]["orderId"], "123456790")
        self.assertEqual([request.method for request in seen], ["GET", "POST"])


    async def test_amend_fixed_tpsl_preserves_full_position_close_quantity_zero(self):
        def handler(request):
            query = parse_qs(request.url.query.decode("ascii"))
            if request.method == "GET":
                row = self._valid_existing_v1_tpsl()
                row["origQty"] = "0"
                return httpx.Response(200, json=[row])
            self.assertEqual(request.content, b"")
            self.assertNotIn("quantity", query)
            self.assertEqual(query["orderId"], ["123456789"])
            response = self._amended_algo()
            response["origQty"] = "0"
            return httpx.Response(200, json={"code": 200, "data": response})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            args = self._valid_amend_args()
            args["client_order_id"] = "old-stop-client"
            args["full_position_close"] = True
            result = await client.amend_fixed_tpsl_order(**args)
        self.assertEqual(result["data"]["origQty"], "0")


    async def test_amend_fixed_tpsl_verifies_empty_response_from_fresh_readback(self):
        get_count = 0

        def handler(request):
            nonlocal get_count
            if request.method == "GET":
                get_count += 1
                row = self._valid_existing_v1_tpsl()
                if get_count > 1:
                    row.update({
                        "orderId": "123456790",
                        "clientOrderId": "new-stop-client",
                        "stopPrice": "64000",
                    })
                return httpx.Response(200, json=[row])
            return httpx.Response(200, json={"code": 200, "data": None})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            result = await client.amend_fixed_tpsl_order(**self._valid_amend_args())
        self.assertEqual(result["readback_source"], "V1_OPEN_ORDERS")
        self.assertEqual(result["data"]["orderId"], "123456790")
        self.assertEqual(result["data"]["stopPrice"], "64000")
        self.assertEqual(get_count, 2)


    async def test_amend_fixed_tpsl_refuses_mismatched_preflight_without_post(self):
        def handler(request):
            if request.method == "GET":
                data = self._valid_existing_v1_tpsl()
                data["symbol"] = "ETH-SWAP-USDT"
                return httpx.Response(200, json=[data])
            raise AssertionError("POST must not be sent after preflight mismatch")

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            with self.assertRaisesRegex(ToobitV2OrderError, "preflight_missing_or_ambiguous"):
                await client.amend_fixed_tpsl_order(**self._valid_amend_args())

    async def test_amend_fixed_tpsl_is_blocked_without_mutation_opt_in(self):
        transport = httpx.MockTransport(
            lambda request: (_ for _ in ()).throw(AssertionError("network must not be used"))
        )
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaises(LiveMutationDisabled):
                await client.amend_fixed_tpsl_order(**self._valid_amend_args())

    async def test_amend_fixed_tpsl_timeout_is_ambiguous_without_retry(self):
        seen = []

        def handler(request):
            seen.append(request)
            if request.method == "GET":
                return httpx.Response(200, json=[self._valid_existing_v1_tpsl()])
            raise httpx.ReadTimeout("simulated timeout")

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            with self.assertRaisesRegex(ToobitV2OrderError, "state_unknown"):
                await client.amend_fixed_tpsl_order(**self._valid_amend_args())
        self.assertEqual([r.method for r in seen], ["GET", "POST"])

    async def test_amend_fixed_tpsl_rejects_response_without_new_exchange_ids(self):
        def handler(request):
            if request.method == "GET":
                return httpx.Response(200, json=[self._valid_existing_v1_tpsl()])
            return httpx.Response(200, json={"code": 200, "data": {
                **self._amended_algo(), "clientOrderId": "",
            }})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            with self.assertRaisesRegex(ToobitV2OrderError, "readback_missing_or_ambiguous"):
                await client.amend_fixed_tpsl_order(**self._valid_amend_args())

    async def test_amend_fixed_tpsl_rejects_invalid_quantity_before_network(self):
        transport = httpx.MockTransport(
            lambda request: (_ for _ in ()).throw(AssertionError("network must not be used"))
        )
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient(
                "key", "secret", http_client=http, mutations_enabled=True
            )
            args = self._valid_amend_args()
            args["quantity"] = "0"
            with self.assertRaisesRegex(ValueError, "quantity_must_be_positive"):
                await client.amend_fixed_tpsl_order(**args)



    async def test_list_open_orders_all_reads_account_wide_and_fails_if_saturated(self):
        seen = []

        def handler(request):
            seen.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v1/futures/openOrders")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertNotIn("symbol", query)
            self.assertEqual(query["limit"], ["1000"])
            self.assertEqual(query["category"], ["USDT"])
            return httpx.Response(200, json=[{
                "symbol": "BTC-SWAP-USDT", "side": "BUY_OPEN", "status": "NEW",
            }])

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.list_open_orders_all()
        self.assertEqual(result["source"], "V1_ACCOUNT_OPEN_ORDERS")
        self.assertEqual(result["data"][0]["side"], "BUY")
        self.assertEqual(result["data"][0]["positionSide"], "LONG")
        self.assertEqual(len(seen), 1)

        saturated_transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"code": 200, "data": [{"symbol": "BTC-SWAP-USDT"}] * 1000}
            )
        )
        async with httpx.AsyncClient(transport=saturated_transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaisesRegex(ToobitV2OrderError, "snapshot_may_be_truncated"):
                await client.list_open_orders_all()


    async def test_user_trade_history_retries_one_transient_transport_failure(self):
        calls = []
        def handler(request):
            calls.append(request)
            if len(calls) == 1:
                raise httpx.ConnectTimeout("temporary", request=request)
            self.assertEqual(request.url.path, "/api/v1/futures/userTrades")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            self.assertIn("timestamp", query)
            return httpx.Response(200, json={"code": 200, "data": []})
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_user_trades(
                symbol="BTC-SWAP-USDT", start_time_ms=1700000000000,
                end_time_ms=1700000001000,
            )
        self.assertEqual(result["data"], [])
        self.assertEqual(len(calls), 2)

    async def test_funding_history_retries_server_error_with_fresh_signed_request(self):
        calls = []
        def handler(request):
            calls.append(request)
            self.assertEqual(request.url.path, "/api/v2/account/balance-flow")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["flowType"], ["FUNDING_SETTLEMENT"])
            self.assertNotIn("category", query)
            self.assertIn("timestamp", query)
            if len(calls) == 1:
                return httpx.Response(503, json={"code": "TEMP", "msg": "unavailable"})
            return httpx.Response(200, json={"code": 200, "data": []})
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_funding_flows(
                start_time_ms=1700000000000, end_time_ms=1700000001000,
            )
        self.assertEqual(result["data"], [])
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0].url.query, calls[1].url.query)

    async def test_history_read_does_not_retry_authentication_failure(self):
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(401, json={"code": -2015, "msg": "invalid api key"})
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaisesRegex(ToobitV2OrderError, "toobit_http_401"):
                await client.get_funding_flows(
                    start_time_ms=1700000000000, end_time_ms=1700000001000,
                )
        self.assertEqual(len(calls), 1)


    async def test_live_v1_funding_history_retries_server_error_with_fresh_signature(self):
        calls = []
        def handler(request):
            calls.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v1/futures/balanceFlow")
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertIn("timestamp", query)
            self.assertIn("signature", query)
            if len(calls) == 1:
                return httpx.Response(503, json={"code": "TEMP", "msg": "unavailable"})
            return httpx.Response(200, json=[{
                "id": "899", "symbol": "BTC-SWAP-USDT", "coin": "USDT",
                "flowType": "FUNDING_SETTLEMENT", "change": "-0.1",
                "created": "1500",
            }])
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_futures_balance_flow(
                symbol="BTC-SWAP-USDT", start_time_ms=1000, end_time_ms=2000,
            )
        self.assertEqual(result["data"][0]["flowType"], "FUNDING_SETTLEMENT")
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0].url.query, calls[1].url.query)

    async def test_account_wide_funding_history_retries_rate_limit_with_retry_after(self):
        calls = []

        def handler(request):
            calls.append(request)
            self.assertNotIn("symbol=", request.url.query.decode("ascii"))
            if len(calls) == 1:
                return httpx.Response(429, headers={"Retry-After": "0.15"}, json={"code": "RATE_LIMIT"})
            return httpx.Response(200, json=[{"id": "900", "symbol": "BTC-SWAP-USDT", "flowType": "FUNDING_SETTLEMENT", "change": "-0.1", "created": "1500"}])

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://api.toobit.com"
        ) as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.get_futures_balance_flow(
                start_time_ms=1000, end_time_ms=2000,
            )
        self.assertEqual(result["data"][0]["id"], "900")
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0].url.query, calls[1].url.query)

    async def test_live_v1_funding_history_does_not_retry_authentication_failure(self):
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(401, json={"code": -2015, "msg": "invalid api key"})
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            with self.assertRaisesRegex(ToobitV2OrderError, "toobit_http_401"):
                await client.get_futures_balance_flow(
                    symbol="BTC-SWAP-USDT", start_time_ms=1000, end_time_ms=2000,
                )
        self.assertEqual(len(calls), 1)

    async def test_v2_regular_history_orders_paginate_account_wide(self):
        calls = []

        def handler(request):
            calls.append(request)
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(request.url.path, "/api/v2/futures/history-orders")
            self.assertEqual(query["category"], ["USDT"])
            self.assertEqual(query["startTime"], ["1000"])
            self.assertEqual(query["endTime"], ["2000"])
            if len(calls) == 1:
                self.assertNotIn("orderId", query)
                data = [
                    {"orderId": "300", "symbol": "BTC-SWAP-USDT", "time": "1900", "type": "MARKET", "side": "SELL", "positionSide": "LONG"},
                    {"orderId": "299", "symbol": "ETH-SWAP-USDT", "time": "1800", "type": "LIMIT", "side": "BUY", "positionSide": "SHORT"},
                ]
            else:
                self.assertEqual(query["orderId"], ["299"])
                data = [
                    {"orderId": "298", "symbol": "BTC-SWAP-USDT", "time": "1700", "type": "MARKET", "side": "SELL", "positionSide": "LONG"},
                ]
            return httpx.Response(200, json={"code": 200, "msg": "success", "data": data})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://api.toobit.com"
        ) as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.list_history_orders_v2_all(
                start_time_ms=1000, end_time_ms=2000, page_size=2, max_pages=3,
            )
        self.assertEqual([row["orderId"] for row in result["data"]], ["300", "299", "298"])
        self.assertEqual(len(calls), 2)

    async def test_v2_history_algo_orders_include_executed_order_id_and_stop_category(self):
        calls = []

        def handler(request):
            calls.append(request)
            query = parse_qs(request.url.query.decode("ascii"))
            self.assertEqual(request.url.path, "/api/v2/futures/history-algo-orders")
            self.assertEqual(query["stopCategory"], ["STOP_PROFIT_LOSS"])
            self.assertEqual(query["category"], ["USDT"])
            self.assertEqual(query["symbol"], ["BTC-SWAP-USDT"])
            return httpx.Response(200, json={"code": 200, "msg": "success", "data": [
                {"orderId": "700", "executedOrderId": "900", "symbol": "BTC-SWAP-USDT", "time": "1900", "type": "STOP_PROFIT_LOSS", "stopOrderType": "STOP_LOSS", "positionSide": "LONG"}
            ]})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://api.toobit.com"
        ) as http:
            client = ToobitV2OrderClient("key", "secret", http_client=http)
            result = await client.list_history_algo_orders_v2_all(
                start_time_ms=1000, end_time_ms=2000, stop_category="STOP_PROFIT_LOSS",
                page_size=2, max_pages=3, symbol="BTC-SWAP-USDT",
            )
        self.assertEqual(result["data"][0]["executedOrderId"], "900")
        self.assertEqual(len(calls), 1)

if __name__ == "__main__":
    unittest.main()
