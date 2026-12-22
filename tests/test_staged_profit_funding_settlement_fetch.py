import unittest

from app.toobit_live_adapter import _fetch_complete_funding_settlements
from app.toobit_v2_order_client import ToobitV2OrderError


def flow(fid, timestamp, symbol):
    return {
        "id": str(fid), "created": str(timestamp),
        "accountType": "FUTURES", "symbol": symbol, "coin": "USDT",
        "flowType": "FUNDING_SETTLEMENT", "change": "-0.01",
    }


class FakeV2FundingClient:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    async def get_funding_flows(self, **kwargs):
        self.calls.append(kwargs)
        return {"code": 200, "data": self.pages.get(kwargs.get("from_id"), [])}


class CompleteFundingSettlementFetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_paginates_all_settlements_and_filters_target_symbol(self):
        client = FakeV2FundingClient({
            None: [flow(30, 3000, "ETHUSDT"), flow(20, 2000, "BTCUSDT")],
            "20": [flow(10, 1000, "BTC-SWAP-USDT")],
        })
        result = await _fetch_complete_funding_settlements(
            client, target_symbol="BTC-SWAP-USDT",
            start_time_ms=900, end_time_ms=3100, page_limit=2,
        )
        self.assertEqual([item["id"] for item in result], ["10", "20"])
        self.assertEqual([call.get("from_id") for call in client.calls], [None, "20"])

    async def test_missing_symbol_fails_closed_even_for_other_contracts(self):
        client = FakeV2FundingClient({
            None: [{
                "id": "30", "created": "3000", "accountType": "FUTURES",
                "coin": "USDT", "flowType": "FUNDING_SETTLEMENT",
                "change": "-0.01",
            }]
        })
        with self.assertRaisesRegex(ToobitV2OrderError, "symbol_missing"):
            await _fetch_complete_funding_settlements(
                client, target_symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=3100, page_limit=2,
            )

    async def test_wrong_account_type_in_funding_only_query_fails_closed(self):
        client = FakeV2FundingClient({
            None: [dict(flow(30, 3000, "BTCUSDT"), accountType="MAIN")]
        })
        with self.assertRaisesRegex(ToobitV2OrderError, "unexpected_account_type"):
            await _fetch_complete_funding_settlements(
                client, target_symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=3100, page_limit=2,
            )

    async def test_wrong_flow_type_in_funding_only_query_fails_closed(self):
        client = FakeV2FundingClient({
            None: [dict(flow(30, 3000, "BTCUSDT"), flowType="TRADE")]
        })
        with self.assertRaisesRegex(ToobitV2OrderError, "unexpected_flow_type"):
            await _fetch_complete_funding_settlements(
                client, target_symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=3100, page_limit=2,
            )

    async def test_non_descending_funding_ids_fail_closed(self):
        client = FakeV2FundingClient({
            None: [flow(20, 2000, "BTCUSDT"), flow(30, 3000, "BTCUSDT")]
        })
        with self.assertRaisesRegex(ToobitV2OrderError, "not_strictly_descending"):
            await _fetch_complete_funding_settlements(
                client, target_symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=3100, page_limit=2,
            )

    async def test_page_saturation_without_completion_fails_closed(self):
        client = FakeV2FundingClient({None: [flow(30, 3000, "BTCUSDT")]})
        with self.assertRaisesRegex(ToobitV2OrderError, "page_limit_reached"):
            await _fetch_complete_funding_settlements(
                client, target_symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=3100,
                page_limit=1, max_pages=1,
            )


if __name__ == "__main__":
    unittest.main()
