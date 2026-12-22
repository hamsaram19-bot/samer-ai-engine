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

    def test_market_and_oi_batches_cover_distinct_symbols(self):
        candidates = [
            (1000 - i, f"SYM{i:03d}-SWAP-USDT", 100.0 + i)
            for i in range(100)
        ]
        market, oi_only, next_symbol = main.paper_select_market_and_oi_batches(
            candidates, "", market_limit=24, oi_limit=24
        )
        market_symbols = {item[1] for item in market}
        oi_symbols = {item[1] for item in oi_only}
        self.assertEqual(len(market), 24)
        self.assertEqual(len(oi_only), 24)
        self.assertFalse(market_symbols & oi_symbols)
        self.assertEqual(next_symbol, "SYM047-SWAP-USDT")

    def test_market_and_oi_batches_advance_full_rotation_without_gaps(self):
        candidates = [
            (1000 - i, f"SYM{i:03d}-SWAP-USDT", 100.0 + i)
            for i in range(100)
        ]
        cursor = ""
        visited = []
        for _ in range(3):
            market, oi_only, cursor = main.paper_select_market_and_oi_batches(
                candidates, cursor, market_limit=24, oi_limit=24
            )
            visited.extend(item[1] for item in market)
            visited.extend(item[1] for item in oi_only)
        self.assertEqual(len(visited), 144)
        # Two complete 48-symbol cycles cover 96 symbols; the third cycle
        # wraps and must include the remaining four before revisiting earlier ones.
        self.assertEqual(len(set(visited[:96])), 96)
        self.assertEqual(len(set(visited)), 100)

    def test_small_universe_does_not_duplicate_symbols_between_batches(self):
        candidates = [
            (100 - i, f"SYM{i:03d}-SWAP-USDT", 100.0 + i)
            for i in range(30)
        ]
        market, oi_only, next_symbol = main.paper_select_market_and_oi_batches(
            candidates, "", market_limit=24, oi_limit=24
        )
        self.assertEqual(len(market), 24)
        self.assertEqual(len(oi_only), 6)
        self.assertFalse({x[1] for x in market} & {x[1] for x in oi_only})
        self.assertEqual(next_symbol, "SYM029-SWAP-USDT")

    def test_oi_refresh_rotation_uses_successful_sample_rate(self):
        self.assertEqual(main.paper_oi_refresh_rotation_minutes(899, 41), 22)
        self.assertEqual(main.paper_oi_refresh_rotation_minutes(899, 48), 19)
        self.assertEqual(main.paper_oi_refresh_rotation_minutes(899, 0), 17)
        self.assertIsNone(main.paper_oi_refresh_rotation_minutes(0, 0))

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
