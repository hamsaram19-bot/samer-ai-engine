import unittest
from unittest.mock import AsyncMock, patch

from app import main


class ToobitOpenInterestTests(unittest.IsolatedAsyncioTestCase):
    async def test_unsupported_open_interest_is_reported_as_optional_data_gap(self):
        with patch.object(main, "optional_toobit_get", new=AsyncMock(return_value=None)):
            result = await main.open_interest("BTCUSDT")
        self.assertEqual(result["status"], "unavailable")
        self.assertIsNone(result["open_interest"])
        self.assertEqual(
            result["reason"],
            "open_interest_endpoint_unsupported_or_temporarily_unavailable",
        )

    async def test_supported_open_interest_payload_is_preserved(self):
        payload = {
            "openInterestList": [
                {"symbol": "BTC-SWAP-USDT", "size": "12.5"}
            ]
        }
        with patch.object(main, "optional_toobit_get", new=AsyncMock(return_value=payload)):
            result = await main.open_interest("BTCUSDT")
        self.assertEqual(result["status"], "connected")
        self.assertEqual(result["open_interest"]["size"], "12.5")

    async def test_open_interest_alias_and_nested_envelope_are_normalized(self):
        payload = {"data": {"symbolId": "BTC-SWAP-USDT", "openInterest": "21.75"}}
        with patch.object(main, "optional_toobit_get", new=AsyncMock(return_value=payload)):
            result = await main.open_interest("BTCUSDT")
        self.assertEqual(result["status"], "connected")
        self.assertEqual(result["open_interest"]["size"], "21.75")

    async def test_non_futures_symbol_is_explicitly_unsupported(self):
        result = await main.open_interest("BTC-USDT")
        self.assertEqual(result["status"], "unsupported_symbol")
        self.assertIsNone(result["open_interest"])


if __name__ == "__main__":
    unittest.main()
