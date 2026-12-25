import unittest
from unittest.mock import AsyncMock, patch

from app.toobit_spot import _fetch_spot_trades_paginated, SpotAdapterError


def trade(trade_id, **extra):
    row = {"id": str(trade_id), "symbol": "BTCUSDT", "orderId": "o-1",
           "price": "100", "qty": "0.01", "commission": "0",
           "commissionAsset": "USDT", "time": "1766600000000", "isBuyer": True}
    row.update(extra)
    return row


class SpotTradePaginationTests(unittest.IsolatedAsyncioTestCase):
    async def test_pages_descending_trade_ids_until_short_page(self):
        with patch("app.toobit_spot._request", new_callable=AsyncMock) as request:
            request.side_effect = [[trade(100), trade(99)], [trade(98)]]
            result = await _fetch_spot_trades_paginated(
                "BTCUSDT", 1766500000000, 1766700000000, page_limit=2, max_pages=3
            )
        self.assertTrue(result["pagination_complete"])
        self.assertEqual(result["page_count"], 2)
        self.assertEqual([x["id"] for x in result["rows"]], ["100", "99", "98"])
        self.assertEqual(request.await_args_list[1].args[2]["fromId"], "99")

    async def test_page_cap_reports_incomplete_not_success(self):
        with patch("app.toobit_spot._request", new_callable=AsyncMock) as request:
            request.return_value = [trade(100), trade(99)]
            result = await _fetch_spot_trades_paginated("BTCUSDT", page_limit=2, max_pages=1)
        self.assertFalse(result["pagination_complete"])
        self.assertTrue(result["possibly_truncated"])

    async def test_non_numeric_trade_id_fails_closed(self):
        with patch("app.toobit_spot._request", new_callable=AsyncMock) as request:
            request.return_value = [trade("not-numeric"), trade(99)]
            with self.assertRaisesRegex(SpotAdapterError, "not_paginatable"):
                await _fetch_spot_trades_paginated("BTCUSDT", page_limit=2, max_pages=2)

    async def test_conflicting_duplicate_trade_id_fails_closed(self):
        with patch("app.toobit_spot._request", new_callable=AsyncMock) as request:
            request.side_effect = [[trade(100), trade(99)], [trade(99, price="101")]]
            with self.assertRaisesRegex(SpotAdapterError, "conflicting_duplicate"):
                await _fetch_spot_trades_paginated("BTCUSDT", page_limit=2, max_pages=3)

    async def test_cursor_must_advance(self):
        with patch("app.toobit_spot._request", new_callable=AsyncMock) as request:
            request.side_effect = [[trade(100), trade(99)], [trade(101), trade(100)]]
            with self.assertRaisesRegex(SpotAdapterError, "cursor_did_not_advance"):
                await _fetch_spot_trades_paginated("BTCUSDT", page_limit=2, max_pages=3)


if __name__ == "__main__":
    unittest.main()
