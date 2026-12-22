import unittest

from app.toobit_live_adapter import _fetch_complete_funding_settlements
from app.toobit_v2_order_client import ToobitV2OrderError


def flow(fid, timestamp, symbol="BTC-SWAP-USDT", coin="USDT", flow_type="FUNDING_SETTLEMENT"):
    return {
        "id": str(fid), "created": str(timestamp),
        "symbol": symbol, "coin": coin,
        "flowType": flow_type, "change": "-0.01",
    }


class FakeV1FundingClient:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    async def get_futures_balance_flow(self, **kwargs):
        self.calls.append(kwargs)
        return {"code": 200, "data": self.pages.get(kwargs.get("from_id"), [])}


class CompleteFundingSettlementFetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_paginates_symbol_scoped_settlements(self):
        client = FakeV1FundingClient({
            None: [flow(30, 3000), flow(20, 2000)],
            "20": [flow(10, 1000)],
        })
        result = await _fetch_complete_funding_settlements(
            client, target_symbol="BTC-SWAP-USDT",
            start_time_ms=900, end_time_ms=3100, page_limit=2,
        )
        self.assertEqual([item["id"] for item in result], ["10", "20", "30"])
        self.assertEqual([call.get("from_id") for call in client.calls], [None, "20"])
        self.assertTrue(all(call["symbol"] == "BTC-SWAP-USDT" for call in client.calls))

    async def test_compact_symbol_alias_with_contract_symbol_id_is_accepted(self):
        item = flow(30, 3000)
        item["symbol"] = "BTCUSDT"
        item["symbolId"] = "BTC-SWAP-USDT"
        client = FakeV1FundingClient({None: [item]})
        result = await _fetch_complete_funding_settlements(
            client, target_symbol="BTC-SWAP-USDT",
            start_time_ms=900, end_time_ms=3100, page_limit=2,
        )
        self.assertEqual([row["id"] for row in result], ["30"])

    async def test_missing_symbol_fails_closed(self):
        client = FakeV1FundingClient({
            None: [{
                "id": "30", "created": "3000",
                "coin": "USDT", "flowType": "FUNDING_SETTLEMENT",
                "change": "-0.01",
            }]
        })
        with self.assertRaisesRegex(ToobitV2OrderError, "symbol_mismatch"):
            await _fetch_complete_funding_settlements(
                client, target_symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=3100, page_limit=2,
            )

    async def test_non_usdt_funding_asset_fails_closed(self):
        client = FakeV1FundingClient({None: [flow(30, 3000, coin="BTC")]})
        with self.assertRaisesRegex(ToobitV2OrderError, "unexpected_funding_settlement_asset"):
            await _fetch_complete_funding_settlements(
                client, target_symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=3100, page_limit=2,
            )

    async def test_non_funding_flow_types_are_excluded(self):
        client = FakeV1FundingClient({None: [flow(30, 3000, flow_type="TRADE")]})
        result = await _fetch_complete_funding_settlements(
            client, target_symbol="BTC-SWAP-USDT",
            start_time_ms=900, end_time_ms=3100, page_limit=2,
        )
        self.assertEqual(result, [])

    async def test_non_descending_funding_ids_fail_closed(self):
        client = FakeV1FundingClient({
            None: [flow(20, 2000), flow(30, 3000)]
        })
        with self.assertRaisesRegex(ToobitV2OrderError, "not_strictly_descending"):
            await _fetch_complete_funding_settlements(
                client, target_symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=3100, page_limit=2,
            )

    async def test_page_saturation_without_completion_fails_closed(self):
        client = FakeV1FundingClient({None: [flow(30, 3000)]})
        with self.assertRaisesRegex(ToobitV2OrderError, "page_limit_reached"):
            await _fetch_complete_funding_settlements(
                client, target_symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=3100,
                page_limit=1, max_pages=1,
            )


if __name__ == "__main__":
    unittest.main()
