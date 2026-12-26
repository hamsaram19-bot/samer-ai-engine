from __future__ import annotations

import unittest

from app.time_exit_policy import TIME_EXIT_AFTER_MS, evaluate_time_exit_eligibility


class TimeExitPolicyTests(unittest.TestCase):
    def setUp(self):
        self.position = {
            "status": "MAPPED",
            "trade_history_verified": True,
            "lifecycle_verified": True,
            "symbol": "BTC-SWAP-USDT",
            "position_side": "LONG",
            "position_key": "toobit-entry:entry-1:order-1",
            "entry_exchange_order_id": "order-1",
            "first_open_time_ms": 1_000_000,
        }

    def test_exactly_six_hours_is_eligible(self):
        result = evaluate_time_exit_eligibility(
            self.position, now_ms=1_000_000 + TIME_EXIT_AFTER_MS
        )
        self.assertTrue(result["eligible"])
        self.assertEqual(result["reason"], "six_hour_holding_period_reached")

    def test_before_six_hours_is_not_eligible(self):
        result = evaluate_time_exit_eligibility(
            self.position, now_ms=1_000_000 + TIME_EXIT_AFTER_MS - 1
        )
        self.assertFalse(result["eligible"])
        self.assertEqual(result["reason"], "six_hour_holding_period_not_reached")

    def test_unmapped_or_unverified_position_is_never_eligible(self):
        for field, value in (
            ("status", "UNRESOLVED"),
            ("trade_history_verified", False),
            ("lifecycle_verified", False),
        ):
            candidate = dict(self.position)
            candidate[field] = value
            self.assertFalse(evaluate_time_exit_eligibility(
                candidate, now_ms=1_000_000 + TIME_EXIT_AFTER_MS
            )["eligible"])

    def test_manual_or_incomplete_identity_is_not_eligible(self):
        for field in ("position_key", "entry_exchange_order_id", "symbol"):
            candidate = dict(self.position)
            candidate[field] = ""
            self.assertFalse(evaluate_time_exit_eligibility(
                candidate, now_ms=1_000_000 + TIME_EXIT_AFTER_MS
            )["eligible"])

    def test_future_or_invalid_timestamp_is_not_eligible(self):
        candidate = dict(self.position, first_open_time_ms=2_000_000)
        self.assertFalse(evaluate_time_exit_eligibility(candidate, now_ms=1_000_000)["eligible"])
        candidate["first_open_time_ms"] = True
        self.assertFalse(evaluate_time_exit_eligibility(
            candidate, now_ms=1_000_000 + TIME_EXIT_AFTER_MS
        )["eligible"])


if __name__ == "__main__":
    unittest.main()
