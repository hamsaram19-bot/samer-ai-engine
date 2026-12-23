import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from app.adaptive_risk_policy import evaluate_and_record_adaptive_risk


class AdaptiveRiskPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "risk.sqlite")
        self.now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.temp.cleanup()

    def evaluate(self, equity, open_risk="0", day_offset=0):
        from datetime import timedelta
        return evaluate_and_record_adaptive_risk(
            equity=equity, existing_open_risk=open_risk,
            candidate_risk_per_unit="1", now=self.now + timedelta(days=day_offset),
            db_path=self.path,
        )

    def test_normal_market_allows_candidate_with_half_percent_risk_budget(self):
        result = self.evaluate("10000", "50")
        self.assertTrue(result.allowed)
        self.assertEqual(result.quantity_risk_budget_usdt, Decimal("50.000"))
        self.assertEqual(result.size_multiplier, Decimal("1"))

    def test_aggregate_limit_scales_remaining_budget_instead_of_global_lock(self):
        result = self.evaluate("10000", "195")
        self.assertTrue(result.allowed)
        self.assertEqual(result.quantity_risk_budget_usdt, Decimal("5.00"))
        exhausted = self.evaluate("10000", "200")
        self.assertFalse(exhausted.allowed)
        self.assertEqual(exhausted.reason, "AGGREGATE_OPEN_RISK_BUDGET_EXHAUSTED")

    def test_daily_drawdown_soft_scales_then_emergency_locks(self):
        self.evaluate("10000")
        soft = self.evaluate("9900")
        self.assertEqual(soft.size_multiplier, Decimal("0.75"))
        half = self.evaluate("9800")
        self.assertEqual(half.size_multiplier, Decimal("0.50"))
        locked = self.evaluate("9600")
        self.assertFalse(locked.allowed)
        self.assertEqual(locked.reason, "ACCOUNT_DRAWDOWN_EMERGENCY_LOCK")

    def test_peak_drawdown_persists_across_utc_day_rollover(self):
        self.evaluate("10000")
        next_day = self.evaluate("9500", day_offset=1)
        self.assertEqual(next_day.peak_drawdown_pct, Decimal("5.00"))
        self.assertEqual(next_day.size_multiplier, Decimal("0.50"))

    def test_correlation_multiplier_scales_per_trade_budget(self):
        result = evaluate_and_record_adaptive_risk(
            equity="10000", existing_open_risk="0", candidate_risk_per_unit="1",
            correlation_risk_multiplier="0.5", now=self.now, db_path=self.path,
        )
        self.assertTrue(result.allowed)
        self.assertEqual(result.quantity_risk_budget_usdt, Decimal("25.000"))
        self.assertEqual(result.correlation_risk_multiplier, Decimal("0.5"))

    def test_invalid_or_naive_inputs_fail_closed(self):
        with self.assertRaises(Exception):
            evaluate_and_record_adaptive_risk(
                equity="NaN", existing_open_risk="0", candidate_risk_per_unit="1",
                now=self.now, db_path=self.path,
            )
        with self.assertRaises(Exception):
            evaluate_and_record_adaptive_risk(
                equity="1000", existing_open_risk="0", candidate_risk_per_unit="1",
                now=datetime(2026, 12, 24), db_path=self.path,
            )


if __name__ == "__main__":
    unittest.main()
