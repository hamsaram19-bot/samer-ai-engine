import unittest
from unittest.mock import patch

from app import main


class LiveCandidateFundingRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_replaces_scan_funding_with_fresh_matching_contract_quote(self):
        signal = {
            "symbol": "BTCUSDT",
            "funding_rate": "0.9",
            "funding_observed_at_ms": 1,
        }

        async def fake_get(path):
            self.assertEqual(
                path, "/api/v1/futures/fundingRate?symbol=BTC-SWAP-USDT"
            )
            return [
                {"symbol": "ETH-SWAP-USDT", "rate": "0.0002"},
                {"symbol": "BTC-SWAP-USDT", "rate": "-0.0001"},
            ]

        with patch.object(main, "optional_toobit_get", side_effect=fake_get):
            await main.refresh_live_candidate_funding(signal)

        self.assertEqual(signal["funding_rate"], "-0.0001")
        self.assertGreater(signal["funding_observed_at_ms"], 0)

    async def test_refresh_clears_old_funding_when_exchange_quote_is_unavailable(self):
        signal = {
            "symbol": "BTC-SWAP-USDT",
            "funding_rate": "0.0001",
            "funding_observed_at_ms": 123,
        }
        with patch.object(main, "optional_toobit_get", return_value=None):
            await main.refresh_live_candidate_funding(signal)

        self.assertIsNone(signal["funding_rate"])
        self.assertIsNone(signal["funding_observed_at_ms"])

    async def test_refresh_rejects_non_finite_funding_quote(self):
        signal = {"symbol": "BTC-SWAP-USDT"}
        with patch.object(
            main,
            "optional_toobit_get",
            return_value=[{"symbol": "BTC-SWAP-USDT", "rate": "NaN"}],
        ):
            await main.refresh_live_candidate_funding(signal)

        self.assertIsNone(signal["funding_rate"])
        self.assertIsNone(signal["funding_observed_at_ms"])


if __name__ == "__main__":
    unittest.main()
