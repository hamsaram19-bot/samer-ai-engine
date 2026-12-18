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


    def test_slippage_is_adverse_for_long_and_short(self):
        reference = 100.0
        self.assertGreater(main.paper_execution_price(reference, "LONG", True), reference)
        self.assertLess(main.paper_execution_price(reference, "LONG", False), reference)
        self.assertLess(main.paper_execution_price(reference, "SHORT", True), reference)
        self.assertGreater(main.paper_execution_price(reference, "SHORT", False), reference)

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
