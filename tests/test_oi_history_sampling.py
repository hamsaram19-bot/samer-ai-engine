import unittest

from app import main


class OpenInterestHistorySamplingTests(unittest.TestCase):
    def setUp(self):
        self.original = main.PAPER.get("oi_history")
        main.PAPER["oi_history"] = {}

    def tearDown(self):
        main.PAPER["oi_history"] = self.original if self.original is not None else {}

    def test_irregular_seventeen_minute_rotation_still_produces_fifteen_minute_change(self):
        start = 1_800_000_000_000
        self.assertIsNone(main.update_oi_history("BTC-SWAP-USDT", 100.0, 100.0, start))
        result = main.update_oi_history(
            "BTC-SWAP-USDT", 103.0, 102.0, start + 17 * 60 * 1000
        )
        self.assertEqual(result["oi_change_pct"], 3.0)
        self.assertEqual(result["price_change_pct"], 2.0)
        self.assertEqual(result["oi_15m_change_pct"], 3.0)
        self.assertEqual(result["price_15m_change_pct"], 2.0)
        self.assertEqual(result["sample_gap_15m_ms"], 17 * 60 * 1000)

    def test_selects_sample_closest_to_fifteen_minutes(self):
        start = 1_800_000_000_000
        samples = [
            (0, 100.0),
            (5, 101.0),
            (11, 102.0),
            (14, 103.0),  # skipped by the five-minute minimum interval
        ]
        for minutes, oi in samples:
            main.update_oi_history(
                "ETH-SWAP-USDT", oi, 200.0, start + minutes * 60 * 1000
            )
        result = main.update_oi_history(
            "ETH-SWAP-USDT", 104.0, 204.0, start + 18 * 60 * 1000
        )
        self.assertEqual(result["sample_gap_15m_ms"], 13 * 60 * 1000)
        self.assertAlmostEqual(result["oi_15m_change_pct"], (104.0 / 101.0 - 1) * 100, places=4)

    def test_no_fifteen_minute_change_when_no_sample_is_in_valid_window(self):
        start = 1_800_000_000_000
        main.update_oi_history("XRP-SWAP-USDT", 100.0, 1.0, start)
        result = main.update_oi_history(
            "XRP-SWAP-USDT", 101.0, 1.01, start + 30 * 60 * 1000
        )
        self.assertIn("oi_change_pct", result)
        self.assertNotIn("oi_15m_change_pct", result)

    def test_fast_scan_revisit_returns_trend_without_storing_redundant_sample(self):
        start = 1_800_000_000_000
        main.update_oi_history("SOL-SWAP-USDT", 100.0, 100.0, start)
        result = main.update_oi_history(
            "SOL-SWAP-USDT", 101.0, 102.0, start + 60 * 1000
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["oi_change_pct"], 1.0)
        self.assertEqual(result["price_change_pct"], 2.0)
        self.assertEqual(len(main.PAPER["oi_history"]["SOL-SWAP-USDT"]), 1)

    def test_fast_scan_revisit_keeps_existing_fifteen_minute_reference(self):
        start = 1_800_000_000_000
        main.update_oi_history("ADA-SWAP-USDT", 100.0, 100.0, start)
        main.update_oi_history(
            "ADA-SWAP-USDT", 102.0, 101.0, start + 15 * 60 * 1000
        )
        result = main.update_oi_history(
            "ADA-SWAP-USDT", 103.0, 102.0, start + 16 * 60 * 1000
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["oi_change_pct"], round((103.0 / 102.0 - 1) * 100, 4))
        self.assertEqual(result["oi_15m_change_pct"], 3.0)
        self.assertEqual(len(main.PAPER["oi_history"]["ADA-SWAP-USDT"]), 2)

    def test_out_of_order_sample_is_rejected(self):
        start = 1_800_000_000_000
        main.update_oi_history("XLM-SWAP-USDT", 100.0, 1.0, start)
        self.assertIsNone(main.update_oi_history(
            "XLM-SWAP-USDT", 101.0, 1.01, start - 60 * 1000
        ))
        self.assertEqual(len(main.PAPER["oi_history"]["XLM-SWAP-USDT"]), 1)


if __name__ == "__main__":
    unittest.main()
