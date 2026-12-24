import asyncio
import unittest
from urllib.parse import parse_qs, urlparse
from datetime import datetime, timezone
from unittest.mock import patch

from fastapi import HTTPException

from app import main


class FuturesMarkPricePaginationTests(unittest.TestCase):
    def test_backtest_requested_history_uses_full_paginated_research_window(self):
        self.assertEqual(main.backtest_exchange_fetch_limit(1000), 1000)
        self.assertEqual(main.backtest_exchange_fetch_limit(2000), 2000)
        self.assertEqual(main.backtest_exchange_fetch_limit(8500), 8500)
        self.assertEqual(main.backtest_exchange_fetch_limit(8640), 8640)
        for invalid in (True, False, 79, 8641, "8640"):
            with self.assertRaises(ValueError):
                main.backtest_exchange_fetch_limit(invalid)

    def test_long_history_is_fetched_in_multiple_exchange_pages(self):
        interval_ms = 900000
        fixed_now = datetime.now(timezone.utc)
        now_ms = int(fixed_now.timestamp() * 1000)
        now_floor = (now_ms // interval_ms) * interval_ms
        calls = []

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now

        async def fake_toobit_get(url):
            calls.append(url)
            query = parse_qs(urlparse(url).query)
            start = int(query["from"][0])
            end = int(query["to"][0])
            limit = int(query["limit"][0])
            self.assertEqual(limit, 2000)
            last_closed = now_floor - interval_ms
            # Toobit mark-price kline treats `from` as exclusive and
            # `to` as inclusive. This catches a one-candle gap at page seams.
            stamps = list(range(start + interval_ms, min(end, last_closed) + 1, interval_ms))[:limit]
            return {
                "code": 200,
                "data": [
                    {
                        "time": stamp,
                        "open": "100",
                        "high": "101",
                        "low": "99",
                        "close": "100.5",
                        "volume": "10",
                    }
                    for stamp in stamps
                ],
            }

        with patch.object(main, "datetime", FixedDatetime), patch.object(
            main, "toobit_get", new=fake_toobit_get
        ):
            candles = asyncio.run(
                main.fetch_closed_futures_mark_price_candles(
                    "BTC-SWAP-USDT", "15m", limit=2500
                )
            )

        self.assertEqual(len(candles), 2500)
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(candles, sorted(candles, key=lambda row: row["time"]))
        self.assertEqual(len({row["time"] for row in candles}), len(candles))
        self.assertEqual(
            [right["time"] - left["time"] for left, right in zip(candles, candles[1:])],
            [interval_ms] * (len(candles) - 1),
        )
        self.assertTrue(all(row["time"] + interval_ms <= now_ms for row in candles))


    def test_repeated_latest_page_stops_at_exchange_retention_boundary(self):
        interval_ms = 900000
        fixed_now = datetime.now(timezone.utc)
        now_ms = int(fixed_now.timestamp() * 1000)
        now_floor = (now_ms // interval_ms) * interval_ms
        calls = []

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now

        latest_start = now_floor - 2000 * interval_ms
        latest_rows = [
            {
                "time": stamp,
                "open": "100",
                "high": "101",
                "low": "99",
                "close": "100.5",
                "volume": "10",
            }
            for stamp in range(latest_start, now_floor, interval_ms)
        ]

        async def repeated_latest_page(_url):
            calls.append(_url)
            return {"code": 200, "data": latest_rows}

        with patch.object(main, "datetime", FixedDatetime), patch.object(
            main, "toobit_get", new=repeated_latest_page
        ):
            candles = asyncio.run(
                main.fetch_closed_futures_mark_price_candles(
                    "BTC-SWAP-USDT", "15m", limit=2500
                )
            )

        self.assertEqual(len(candles), 2000)
        self.assertEqual(len(calls), 2)
        self.assertEqual(candles[0]["time"], latest_start)
        self.assertEqual(candles[-1]["time"], now_floor - interval_ms)

    def test_rejects_history_beyond_supported_90_day_window(self):
        with self.assertRaises(HTTPException) as raised:
            asyncio.run(
                main.fetch_closed_futures_mark_price_candles(
                    "BTC-SWAP-USDT", "15m", limit=8641
                )
            )
        self.assertEqual(raised.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
