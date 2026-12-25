import unittest
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse
from unittest.mock import AsyncMock, patch

from app.main import fetch_closed_candles


class ToobitTerminalDuplicatePageTests(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_only_final_page_does_not_fail_or_create_gaps(self):
        interval = 900_000
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        aligned_now = (now_ms // interval) * interval
        pages = []

        def candle(stamp):
            return [stamp, "100.0", "102.0", "99.0", "101.0", "25.0"]

        async def fake_toobit_get(path):
            params = parse_qs(urlparse(path).query)
            start = int(params["startTime"][0])
            page_index = len(pages)
            pages.append(start)
            if page_index == 0:
                # The exchange's retained history starts 23 bars after our
                # requested cursor, returning a short first page.
                return [candle(start + offset * interval) for offset in range(23, 1001)]
            if page_index in (1, 2):
                return [candle(start + offset * interval) for offset in range(1, 1001)]
            if page_index == 3:
                # The last short page includes its start boundary and the
                # currently forming candle, like the live Toobit response.
                count = (aligned_now - start) // interval + 1
                return [candle(start + offset * interval) for offset in range(count)]
            # Toobit can repeat the last candle when no newer bar exists.
            return [candle(start)]

        with patch("app.main.toobit_get", new=AsyncMock(side_effect=fake_toobit_get)):
            candles = await fetch_closed_candles("BTC-SWAP-USDT", "15m", limit=3500)

        self.assertEqual(len(pages), 5)
        self.assertEqual(len(candles), 3499)
        timestamps = [row["time"] for row in candles]
        self.assertTrue(all(b - a == interval for a, b in zip(timestamps, timestamps[1:])))
        self.assertTrue(all(row["volume"] == 25.0 for row in candles))
        self.assertLess(candles[-1]["time"] + interval, now_ms)


if __name__ == "__main__":
    unittest.main()
