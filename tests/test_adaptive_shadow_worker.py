import unittest
from unittest.mock import patch

from app.adaptive_shadow_worker import (
    adaptive_shadow_interval_seconds,
    adaptive_shadow_summary,
    adaptive_shadow_worker_enabled,
)


class AdaptiveShadowWorkerTests(unittest.TestCase):
    def test_worker_defaults_off(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertFalse(adaptive_shadow_worker_enabled())

    def test_worker_requires_explicit_opt_in(self):
        with patch.dict("os.environ", {"SAMER_TOOBIT_ADAPTIVE_SHADOW_ENABLED": "true"}, clear=True):
            self.assertTrue(adaptive_shadow_worker_enabled())

    def test_interval_defaults_and_is_clamped(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(adaptive_shadow_interval_seconds(), 300)
        with patch.dict("os.environ", {"SAMER_TOOBIT_ADAPTIVE_SHADOW_INTERVAL_SECONDS": "10"}):
            self.assertEqual(adaptive_shadow_interval_seconds(), 60)
        with patch.dict("os.environ", {"SAMER_TOOBIT_ADAPTIVE_SHADOW_INTERVAL_SECONDS": "9000"}):
            self.assertEqual(adaptive_shadow_interval_seconds(), 3600)

    def test_summary_contains_only_aggregate_counts(self):
        result = {
            "mode": "ADAPTIVE_SHADOW_ONLY", "positions_evaluated": 3,
            "action_counts": {"HOLD": 1, "UPDATE_PROTECTION": 1, "CLOSE_AND_REEVALUATE": 1},
            "exchange_mutations": 0, "live_order_submission": False,
            "reverse_entries_allowed": False,
            "decision_log": [{"decisions": [{"symbol": "BTCUSDT", "mark_price": 123}]}],
        }
        summary = adaptive_shadow_summary(result)
        self.assertEqual(summary, {
            "positions_evaluated": 3, "hold_count": 1, "update_protection_count": 1,
            "close_and_reevaluate_count": 1, "exchange_mutations": 0,
        })
        self.assertNotIn("symbol", summary)
        self.assertNotIn("mark_price", summary)

    def test_rejects_mutation_or_reverse_entry_claim(self):
        for changes in ({"exchange_mutations": 1}, {"reverse_entries_allowed": True},
                        {"live_order_submission": True}):
            result = {
                "mode": "ADAPTIVE_SHADOW_ONLY", "positions_evaluated": 0,
                "action_counts": {"HOLD": 0, "UPDATE_PROTECTION": 0, "CLOSE_AND_REEVALUATE": 0},
                "exchange_mutations": 0, "live_order_submission": False,
                "reverse_entries_allowed": False,
            }
            result.update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                adaptive_shadow_summary(result)


if __name__ == "__main__":
    unittest.main()
