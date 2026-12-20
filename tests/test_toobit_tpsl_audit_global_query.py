import hashlib
import hmac
from urllib.parse import parse_qs

import httpx
import pytest

from app.toobit_v2_order_client import ToobitV2OrderClient


@pytest.mark.asyncio
async def test_open_algo_orders_omits_symbol_and_accepts_all_symbols():
    seen = []

    def handler(request):
        seen.append(request)
        assert request.method == "GET"
        assert request.url.path == "/api/v2/futures/open-algo-orders"
        query = parse_qs(request.url.query.decode("ascii"))
        assert "symbol" not in query
        assert query["stopCategory"] == ["STOP_PROFIT_LOSS"]
        assert query["recvWindow"] == ["5000"]
        unsigned = request.url.query.decode("ascii").split("&signature=", 1)[0]
        expected = hmac.new(b"secret", unsigned.encode("ascii"), hashlib.sha256).hexdigest()
        assert query["signature"] == [expected]
        return httpx.Response(200, json={"code": 200, "data": [
            {"symbol": "BTC-SWAP-USDT", "orderId": "1", "status": "ORDER_NEW"},
            {"symbol": "ETH-SWAP-USDT", "orderId": "2", "status": "ORDER_NEW"},
        ]})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.toobit.com"
    ) as http:
        client = ToobitV2OrderClient("key", "secret", http_client=http)
        payload = await client.list_open_algo_orders(symbol="BTC-SWAP-USDT")

    assert payload["source"] == "V2_OPEN_ALGO_ORDERS"
    assert [row["symbol"] for row in payload["data"]] == [
        "BTC-SWAP-USDT", "ETH-SWAP-USDT"
    ]
    assert len(seen) == 1
