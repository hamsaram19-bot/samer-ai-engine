import re

import httpx
import pytest

from app.toobit_v2_order_client import (
    LiveMutationDisabled,
    ToobitV2OrderClient,
)


@pytest.mark.asyncio
async def test_mutations_are_disabled_by_default():
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"code": 0, "data": {}})
    )
    async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
        client = ToobitV2OrderClient("key", "secret", http_client=http)
        with pytest.raises(LiveMutationDisabled):
            await client.create_order({
                "category": "USDT", "symbol": "BTC-SWAP-USDT",
                "newClientOrderId": "samer-test-1",
            })
        with pytest.raises(LiveMutationDisabled):
            await client.cancel_order(
                symbol="BTC-SWAP-USDT", orig_client_order_id="samer-test-1"
            )


@pytest.mark.asyncio
async def test_create_order_posts_exact_json_once_and_does_not_retry():
    seen = []

    def handler(request):
        seen.append(request)
        assert request.method == "POST"
        assert request.url.path == "/api/v2/futures/order"
        assert request.headers["X-BB-APIKEY"] == "key"
        assert request.content == (
            b'{"category":"USDT","symbol":"BTC-SWAP-USDT",'
            b'"newClientOrderId":"samer-test-2","quantity":"1"}'
        )
        assert re.search(r"signature=[0-9a-f]{64}$", str(request.url))
        return httpx.Response(200, json={"code": 0, "orderId": "fake-123"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
        client = ToobitV2OrderClient(
            "key", "secret", http_client=http, mutations_enabled=True
        )
        result = await client.create_order({
            "category": "USDT", "symbol": "BTC-SWAP-USDT",
            "newClientOrderId": "samer-test-2", "quantity": "1",
        })
        assert result["orderId"] == "fake-123"
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_read_and_cancel_use_client_order_id_and_signed_query():
    seen = []

    def handler(request):
        seen.append(request)
        assert "origClientOrderId=samer-test-3" in str(request.url)
        assert re.search(r"signature=[0-9a-f]{64}$", str(request.url))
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
    assert [request.method for request in seen] == ["GET", "DELETE"]


@pytest.mark.asyncio
async def test_rejects_non_object_exchange_response():
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=[]))
    async with httpx.AsyncClient(transport=transport, base_url="https://api.toobit.com") as http:
        client = ToobitV2OrderClient("key", "secret", http_client=http)
        with pytest.raises(Exception, match="toobit_unexpected_response_shape"):
            await client.get_order(
                symbol="BTC-SWAP-USDT", orig_client_order_id="samer-test-4"
            )
