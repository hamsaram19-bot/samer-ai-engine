import unittest

from app.toobit_live_adapter import _fetch_complete_futures_balance_flow
from app.toobit_v2_order_client import ToobitV2OrderError


def flow(fid, timestamp, symbol="BTC-SWAP-USDT"):
    return {
        "id": str(fid), "created": str(timestamp),
        "symbol": symbol, "coin": "USDT",
        "flowType": "FUNDING_SETTLEMENT", "change": "-0.01",
    }


class FakeFlowClient:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    async def get_futures_balance_flow(self, **kwargs):
        self.calls.append(kwargs)
        return {"code": 200, "data": self.pages.get(kwargs.get("from_id"), [])}


class CompleteFundingFlowFetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_paginates_all_symbol_flow_pages(self):
        client = FakeFlowClient({
            None: [flow(30, 3000), flow(20, 2000)],
            "20": [flow(10, 1000)],
        })
        result = await _fetch_complete_futures_balance_flow(
            client, symbol="BTC-SWAP-USDT",
            start_time_ms=900, end_time_ms=3100, page_limit=2,
        )
        self.assertEqual([item["id"] for item in result], ["10", "20", "30"])
        self.assertEqual([call.get("from_id") for call in client.calls], [None, "20"])

    async def test_saturated_pages_without_completion_fail_closed(self):
        client = FakeFlowClient({None: [flow(30, 3000)]})
        with self.assertRaisesRegex(ToobitV2OrderError, "page_limit_reached"):
            await _fetch_complete_futures_balance_flow(
                client, symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=3100,
                page_limit=1, max_pages=1,
            )

    async def test_non_descending_flow_ids_fail_closed(self):
        client = FakeFlowClient({None: [flow(20, 2000), flow(30, 3000)]})
        with self.assertRaisesRegex(ToobitV2OrderError, "not_strictly_descending"):
            await _fetch_complete_futures_balance_flow(
                client, symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=3100, page_limit=2,
            )

    async def test_symbol_mismatch_fails_closed(self):
        client = FakeFlowClient({None: [flow(30, 3000, symbol="ETH-SWAP-USDT")]})
        with self.assertRaisesRegex(ToobitV2OrderError, "symbol_mismatch"):
            await _fetch_complete_futures_balance_flow(
                client, symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=3100, page_limit=2,
            )

    async def test_out_of_range_flow_timestamp_fails_closed(self):
        client = FakeFlowClient({None: [flow(30, 800)]})
        with self.assertRaisesRegex(ToobitV2OrderError, "outside_requested_time_range"):
            await _fetch_complete_futures_balance_flow(
                client, symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=3100, page_limit=2,
            )

    async def test_history_window_over_90_days_is_rejected_before_io(self):
        client = FakeFlowClient({})
        with self.assertRaisesRegex(ValueError, "window_exceeds"):
            await _fetch_complete_futures_balance_flow(
                client, symbol="BTC-SWAP-USDT",
                start_time_ms=1, end_time_ms=90 * 24 * 60 * 60 * 1000 + 2,
            )
        self.assertEqual(client.calls, [])


if __name__ == "__main__":
    unittest.main()
