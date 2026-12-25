import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

from app.main import fetch_closed_candles


class ToobitKlinePaginationTests(unittest.IsolatedAsyncioTestCase):
    async def test_exclusive_start_time_does_not_skip_page_boundary_candles(self):
        interval = 900_000
        requests = []

        async def fake_toobit_get(path):
            params = parse_qs(urlparse(path).query)
            start = int(params["startTime"][0])
            end = int(params["endTime"][0])
            requests.append(start)
            rows = []
            stamp = start + interval
            while stamp <= end:
                price = 100.0 + len(rows) * 0.01
                rows.append([
                    stamp, str(price), str(price + 1), str(price - 1),
                    str(price + 0.1), "25.0",
                ])
                stamp += interval
            return rows

        with patch("app.main.toobit_get", new=AsyncMock(side_effect=fake_toobit_get)):
            candles = await fetch_closed_candles("BTC-SWAP-USDT", "15m", limit=1000)

        self.assertEqual(len(requests), 2)
        # startTime is exclusive: reusing the last timestamp returns the next bar.
        self.assertEqual(requests[1] - requests[0], 1000 * interval)
        self.assertEqual(len(candles), 1000)
        times = [row["time"] for row in candles]
        self.assertTrue(all(b - a == interval for a, b in zip(times, times[1:])))
        self.assertTrue(all(row["volume"] == 25.0 for row in candles))


if __name__ == "__main__":
    unittest.main()
