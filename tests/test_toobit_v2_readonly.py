from app.toobit_v2_readonly import parse_open_tpsl_payload, signed_v2_query


def test_v2_query_signature_is_appended_to_exact_encoded_query():
    result = signed_v2_query("secret", {"symbol": "BTC-SWAP-USDT", "timestamp": 123})
    assert result.startswith("symbol=BTC-SWAP-USDT&timestamp=123&signature=")
    assert len(result.rsplit("=", 1)[1]) == 64


def test_open_tpsl_parser_returns_only_effective_stop_and_tp_fields():
    payload = {
        "code": 200,
        "msg": "success",
        "data": [
            {
                "orderId": "123", "clientOrderId": "cid", "symbol": "BTC-SWAP-USDT",
                "type": "STOP_PROFIT_LOSS_MARKET", "side": "SELL", "positionSide": "LONG",
                "status": "ORDER_NEW", "stopPrice": "64000", "triggerBy": "MARK_PRICE",
                "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP", "origQty": "2",
                "accountId": "must-not-leak",
            },
            {"status": "ORDER_NOT_EFFECTIVE", "stopOrderType": "STOP_LOSS"},
        ],
    }
    rows = parse_open_tpsl_payload(payload)
    assert len(rows) == 1
    assert rows[0]["orderId"] == "123"
    assert rows[0]["origQty"] == "2"
    assert "accountId" not in rows[0]


def test_parser_rejects_non_success_payload():
    try:
        parse_open_tpsl_payload({"code": -1, "data": []})
    except ValueError as exc:
        assert str(exc) == "unexpected_exchange_response"
    else:
        raise AssertionError("invalid response accepted")

import asyncio
import unittest
from unittest.mock import AsyncMock

from app import toobit_v2_readonly as readonly


class OpenTPSLSnapshotCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_symbol_audits_share_one_batch_exchange_read(self):
        readonly._OPEN_TPSL_CACHE.clear()
        self.addCleanup(readonly._OPEN_TPSL_CACHE.clear)
        row = {
            "orderId": "123", "clientOrderId": "cid", "symbol": "BTC-SWAP-USDT",
            "side": "SELL", "positionSide": "LONG", "status": "ORDER_NEW",
            "stopPrice": "64000", "triggerBy": "MARK_PRICE",
            "stopOrderType": "STOP_LOSS", "origQty": "2",
        }
        client = type("FakeClient", (), {})()
        client.list_open_algo_orders_all = AsyncMock(return_value={
            "code": 200, "data": [row], "source": "V1_OPEN_ORDERS_STOP_PROFIT_LOSS_PAGED",
        })
        first, second = await asyncio.gather(
            readonly._cached_open_tpsl_payload(client, "key", "secret"),
            readonly._cached_open_tpsl_payload(client, "key", "secret"),
        )
        self.assertEqual(client.list_open_algo_orders_all.await_count, 1)
        self.assertEqual(first["data"], second["data"])
        self.assertEqual(first["data"][0]["symbol"], "BTC-SWAP-USDT")
