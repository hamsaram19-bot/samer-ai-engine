import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import app.main as main


class LiveFuturesMarketConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def test_depth_and_trades_use_canonical_futures_symbol(self):
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        requested = []

        async def fake_get(path):
            requested.append(path)
            if path.startswith("/quote/v1/depth?"):
                return {
                    "t": now_ms,
                    "b": [["100", "5"], ["99", "2"]],
                    "a": [["101", "1"], ["102", "1"]],
                }
            if path.startswith("/quote/v1/trades?"):
                return [{"p": "100", "q": "1", "t": now_ms, "ibm": False}]
            if path.startswith("/api/v1/futures/fundingRate?"):
                return [{"symbol": "BTC-SWAP-USDT", "rate": "0.001", "period": "8H"}]
            if path.startswith("/quote/v1/openInterest?"):
                return {"openInterestList": [{"symbol": "BTC-SWAP-USDT", "size": "100"}]}
            if path.startswith("/quote/v1/globalLongShortAccountRatio?"):
                return [{"symbol": "BTC-SWAP-USDT", "timeStamp": now_ms,
                         "longAccount": "0.55", "longShortRatio": "1.22"}]
            raise AssertionError(f"unexpected market request: {path}")

        with patch("app.main.optional_toobit_get", new=AsyncMock(side_effect=fake_get)):
            result = await main.fetch_paper_market_confirmation("BTC-SWAP-USDT")

        self.assertIn("/quote/v1/depth?symbol=BTC-SWAP-USDT&limit=20", requested)
        self.assertIn("/quote/v1/trades?symbol=BTC-SWAP-USDT&limit=60", requested)
        self.assertIsNotNone(result["orderbook_imbalance"])
        self.assertIsNotNone(result["trade_flow_imbalance"])
