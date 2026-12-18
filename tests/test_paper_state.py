import unittest
from fastapi import HTTPException

from app import main


def valid_snapshot():
    return {
        "enabled": True,
        "initial_balance": 10000.0,
        "balance": 9990.0,
        "equity": 9990.0,
        "positions": {},
        "trades": [],
        "events": [],
        "day": "2026-12-19",
        "day_start": 10000.0,
        "locked": False,
        "last_scan": None,
        "last_error": None,
        "scanned": 0,
    }


class PaperSnapshotValidationTests(unittest.TestCase):
    def test_valid_snapshot_is_accepted(self):
        self.assertEqual(main.validate_paper_snapshot(valid_snapshot())["balance"], 9990.0)

    def test_non_object_is_rejected(self):
        with self.assertRaises(ValueError):
            main.validate_paper_snapshot([])

    def test_missing_required_field_is_rejected(self):
        data = valid_snapshot()
        del data["positions"]
        with self.assertRaises(ValueError):
            main.validate_paper_snapshot(data)

    def test_nan_balance_is_rejected(self):
        data = valid_snapshot()
        data["balance"] = float("nan")
        with self.assertRaises(ValueError):
            main.validate_paper_snapshot(data)

    def test_invalid_collection_is_rejected(self):
        data = valid_snapshot()
        data["trades"] = {}
        with self.assertRaises(ValueError):
            main.validate_paper_snapshot(data)


    def test_negative_market_confirmation_counter_is_rejected(self):
        data = valid_snapshot()
        data["signals_rejected"] = -1
        with self.assertRaises(ValueError):
            main.validate_paper_snapshot(data)

    def test_slippage_is_adverse_for_long_and_short(self):
        reference = 100.0
        self.assertGreater(main.paper_execution_price(reference, "LONG", True), reference)
        self.assertLess(main.paper_execution_price(reference, "LONG", False), reference)
        self.assertLess(main.paper_execution_price(reference, "SHORT", True), reference)
        self.assertGreater(main.paper_execution_price(reference, "SHORT", False), reference)

    def test_scan_rotation_covers_entire_universe_without_duplicates(self):
        universe = [(float(100 - i), f"ASSET-{i}", 1.0) for i in range(19)]
        cursor = 0
        seen = []
        for _ in range(3):
            batch, cursor = main.paper_select_batch(universe, cursor, 8)
            seen.extend(item[1] for item in batch)
        self.assertEqual(len(seen), 19)
        self.assertEqual(len(set(seen)), 19)

    def test_scan_rotation_stops_at_end_then_restarts(self):
        universe = [(1.0, f"ASSET-{i}", 1.0) for i in range(10)]
        batch, next_cursor = main.paper_select_batch(universe, 8, 8)
        self.assertEqual([x[1] for x in batch], ["ASSET-8", "ASSET-9"])
        self.assertEqual(next_cursor, 0)

class MarketConfirmationTests(unittest.TestCase):
    def test_long_requires_buy_side_orderbook_confirmation(self):
        result = main.market_confirmation_decision("LONG", 0.20, 0.0001, 0.55)
        self.assertTrue(result["eligible"])

    def test_short_requires_sell_side_orderbook_confirmation(self):
        result = main.market_confirmation_decision("SHORT", -0.20, -0.0001, 0.45)
        self.assertTrue(result["eligible"])

    def test_missing_or_stale_orderbook_fails_closed(self):
        result = main.market_confirmation_decision("LONG", None, 0.0, 0.5)
        self.assertFalse(result["eligible"])
        self.assertEqual(result["reason"], "ORDERBOOK_UNAVAILABLE")

    def test_crowded_long_funding_and_positioning_blocks_long(self):
        result = main.market_confirmation_decision("LONG", 0.20, 0.001, 0.80)
        self.assertFalse(result["eligible"])

    def test_opposing_orderbook_blocks_entry(self):
        result = main.market_confirmation_decision("LONG", -0.25, 0.0, 0.5)
        self.assertFalse(result["eligible"])
    def test_open_interest_and_price_buildup_confirms_long(self):
        result = main.market_confirmation_decision("LONG", 0.20, 0.0, 0.5, 1.2, 0.6)
        self.assertTrue(result["eligible"])
        self.assertEqual(result["oi_signal"], "POSITION_BUILDUP_CONFIRMS")

    def test_open_interest_buildup_against_direction_reduces_score(self):
        result = main.market_confirmation_decision("LONG", 0.20, 0.0, 0.5, 1.2, -0.6)
        self.assertFalse(result["eligible"])
        self.assertEqual(result["oi_signal"], "POSITION_BUILDUP_OPPOSES")

    def test_open_interest_history_requires_two_samples_and_minimum_gap(self):
        old = main.PAPER.get("oi_history", {})
        try:
            main.PAPER["oi_history"] = {}
            self.assertIsNone(main.update_oi_history("TEST-SWAP-USDT", 100, 100, 1_000_000))
            self.assertIsNone(main.update_oi_history("TEST-SWAP-USDT", 101, 101, 1_100_000))
            trend = main.update_oi_history("TEST-SWAP-USDT", 102, 102, 1_400_000)
            self.assertIsNotNone(trend)
            self.assertGreater(trend["oi_change_pct"], 0)
            self.assertEqual(len(main.PAPER["oi_history"]["TEST-SWAP-USDT"]), 2)
        finally:
            main.PAPER["oi_history"] = old

    def test_invalid_open_interest_history_snapshot_is_rejected(self):
        data = valid_snapshot()
        data["oi_history"] = {"BTC-SWAP-USDT": [{"time_ms": 1, "open_interest": -1, "price": 100}]}
        with self.assertRaises(ValueError):
            main.validate_paper_snapshot(data)



class PaperResumeSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_fails_closed_without_restored_snapshot(self):
        old = main.PAPER.get("state_restored")
        old_enabled = main.PAPER["enabled"]
        try:
            main.PAPER["state_restored"] = False
            main.PAPER["enabled"] = False
            with self.assertRaises(HTTPException) as ctx:
                await main.paper_resume()
            self.assertEqual(ctx.exception.status_code, 503)
            self.assertFalse(main.PAPER["enabled"])
        finally:
            main.PAPER["state_restored"] = old
            main.PAPER["enabled"] = old_enabled


if __name__ == "__main__":
    unittest.main()
