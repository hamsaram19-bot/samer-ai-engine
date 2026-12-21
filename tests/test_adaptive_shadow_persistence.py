import os
import tempfile
import unittest
from unittest.mock import patch

from app.persistence import list_adaptive_shadow_summaries, save_adaptive_shadow_summary


class AdaptiveShadowPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp.name, "samer.sqlite3")
        self.env = patch.dict(os.environ, {"SAMER_SQLITE_PATH": self.path})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def summary(self):
        return {
            "positions_evaluated": 4, "hold_count": 2,
            "update_protection_count": 1, "close_and_reevaluate_count": 1,
            "exchange_mutations": 0,
        }

    def test_persists_only_aggregate_counts(self):
        self.assertTrue(save_adaptive_shadow_summary(self.summary(), "2026-12-21T00:00:00Z"))
        rows = list_adaptive_shadow_summaries()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["positions_evaluated"], 4)
        self.assertEqual(rows[0]["exchange_mutations"], 0)
        self.assertNotIn("symbol", rows[0])
        self.assertNotIn("mark_price", rows[0])

    def test_rejects_nonzero_mutations_and_inconsistent_counts(self):
        bad = self.summary()
        bad["exchange_mutations"] = 1
        with self.assertRaises(ValueError):
            save_adaptive_shadow_summary(bad, "2026-12-21T00:00:00Z")
        bad = self.summary()
        bad["positions_evaluated"] = 1
        with self.assertRaises(ValueError):
            save_adaptive_shadow_summary(bad, "2026-12-21T00:00:00Z")

    def test_retains_only_newest_rows(self):
        for i in range(4):
            save_adaptive_shadow_summary(self.summary(), f"2026-12-21T00:00:0{i}Z", max_rows=2)
        self.assertEqual(len(list_adaptive_shadow_summaries()), 2)


if __name__ == "__main__":
    unittest.main()
