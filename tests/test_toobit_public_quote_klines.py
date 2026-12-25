import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from app.main import fetch_closed_candles


class ToobitPublicQuoteKlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_canonical_futures_symbol_is_normalized_to_quote_symbol(self):
        interval = 900_000
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        now_aligned = (now_ms // interval) * interval
        rows = []
        start = now_aligned - 200 * interval
        for index in range(102):
            stamp = start + index * interval
            rows.append([
                stamp, "100.0", "102.0", "99.0", "101.0", "25.0",
            ])

        async def fake_toobit_get(path):
            self.assertIn("symbol=BTCUSDT", path)
            self.assertNotIn("BTC-SWAP-USDT", path)
            self.assertIn("interval=15m", path)
            return rows

        with patch("app.main.toobit_get", new=AsyncMock(side_effect=fake_toobit_get)):
            candles = await fetch_closed_candles("BTC-SWAP-USDT", "15m", limit=100)

        self.assertEqual(len(candles), 100)
        self.assertTrue(all(candle["volume"] == 25.0 for candle in candles))


if __name__ == "__main__":
    unittest.main()
