import unittest

from app.toobit_live_adapter import _fetch_complete_user_trade_history
from app.toobit_v2_order_client import ToobitV2OrderError


def row(trade_id, timestamp, symbol="BTC-SWAP-USDT"):
    return {
        "id": str(trade_id), "time": str(timestamp),
        "symbol": symbol, "orderId": f"order-{trade_id}",
    }


class FakeTradeClient:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    async def get_user_trades(self, **kwargs):
        self.calls.append(kwargs)
        return {"code": 200, "data": self.pages.get(kwargs.get("from_id"), [])}


class CompleteTradeHistoryFetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_paginates_all_descending_trade_id_pages(self):
        client = FakeTradeClient({
            None: [row(12, 1200), row(11, 1100)],
            "11": [row(10, 1000)],
        })
        result = await _fetch_complete_user_trade_history(
            client, symbol="BTC-SWAP-USDT",
            start_time_ms=900, end_time_ms=1300, page_limit=2,
        )
        self.assertEqual([item["id"] for item in result], ["10", "11", "12"])
        self.assertEqual([call.get("from_id") for call in client.calls], [None, "11"])

    async def test_non_descending_trade_ids_fail_closed(self):
        client = FakeTradeClient({None: [row(11, 1100), row(12, 1200)]})
        with self.assertRaisesRegex(ToobitV2OrderError, "not_strictly_descending"):
            await _fetch_complete_user_trade_history(
                client, symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=1300, page_limit=2,
            )

    async def test_saturated_page_limit_without_final_page_fails_closed(self):
        client = FakeTradeClient({None: [row(12, 1200)]})
        with self.assertRaisesRegex(ToobitV2OrderError, "page_limit_reached"):
            await _fetch_complete_user_trade_history(
                client, symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=1300,
                page_limit=1, max_pages=1,
            )

    async def test_pagination_without_new_ids_fails_closed(self):
        page = [row(12, 1200), row(11, 1100)]
        client = FakeTradeClient({None: page, "11": page})
        with self.assertRaisesRegex(ToobitV2OrderError, "made_no_progress"):
            await _fetch_complete_user_trade_history(
                client, symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=1300, page_limit=2,
            )

    async def test_conflicting_duplicate_trade_id_fails_closed(self):
        client = FakeTradeClient({
            None: [row(12, 1200), row(11, 1100)],
            "11": [row(12, 1250)],
        })
        with self.assertRaisesRegex(ToobitV2OrderError, "conflicting_duplicate_user_trade"):
            await _fetch_complete_user_trade_history(
                client, symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=1300, page_limit=2,
            )

    async def test_out_of_range_trade_timestamp_fails_closed(self):
        client = FakeTradeClient({None: [row(12, 800)]})
        with self.assertRaisesRegex(ToobitV2OrderError, "outside_requested_time_range"):
            await _fetch_complete_user_trade_history(
                client, symbol="BTC-SWAP-USDT",
                start_time_ms=900, end_time_ms=1300, page_limit=2,
            )

    async def test_history_window_over_90_days_is_rejected_before_io(self):
        client = FakeTradeClient({})
        with self.assertRaisesRegex(ValueError, "window_exceeds"):
            await _fetch_complete_user_trade_history(
                client, symbol="BTC-SWAP-USDT",
                start_time_ms=1, end_time_ms=90 * 24 * 60 * 60 * 1000 + 2,
            )
        self.assertEqual(client.calls, [])


if __name__ == "__main__":
    unittest.main()
