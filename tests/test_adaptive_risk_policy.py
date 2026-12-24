import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from app.adaptive_risk_policy import evaluate_and_record_adaptive_risk, risk_policy_report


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

    def test_risk_policy_report_is_the_canonical_live_policy(self):
        report = risk_policy_report()
        self.assertEqual(report["policy_version"], "samer-adaptive-risk-v2")
        self.assertEqual(report["per_trade_risk_pct"], "0.500")
        self.assertEqual(report["portfolio_open_risk_soft_target_pct"], "2.0")
        self.assertEqual(report["portfolio_open_risk_emergency_lock_pct"], "5.0")
        self.assertEqual(
            report["aggregate_risk_size_scaling_pct"],
            {"1.0": "0.90", "2.0": "0.80", "3.0": "0.65", "4.0": "0.50"},
        )
        self.assertEqual(report["daily_drawdown_emergency_lock_pct"], "8.0")
        self.assertEqual(report["peak_drawdown_emergency_lock_pct"], "15.0")

    def test_normal_market_allows_candidate_with_half_percent_risk_budget(self):
        result = self.evaluate("10000", "50")
        self.assertTrue(result.allowed)
        self.assertEqual(result.quantity_risk_budget_usdt, Decimal("50.000"))
        self.assertEqual(result.size_multiplier, Decimal("1"))

    def test_aggregate_soft_target_scales_size_without_blocking_until_emergency(self):
        one_pct = self.evaluate("10000", "100")
        self.assertTrue(one_pct.allowed)
        self.assertEqual(one_pct.aggregate_size_multiplier, Decimal("0.90"))
        self.assertEqual(one_pct.quantity_risk_budget_usdt, Decimal("45.000"))

        soft_target = self.evaluate("10000", "200")
        self.assertTrue(soft_target.allowed)
        self.assertEqual(soft_target.aggregate_size_multiplier, Decimal("0.80"))
        self.assertEqual(soft_target.quantity_risk_budget_usdt, Decimal("40.000"))

        elevated = self.evaluate("10000", "300")
        self.assertTrue(elevated.allowed)
        self.assertEqual(elevated.aggregate_size_multiplier, Decimal("0.65"))
        self.assertEqual(elevated.quantity_risk_budget_usdt, Decimal("32.500"))

        severe = self.evaluate("10000", "400")
        self.assertTrue(severe.allowed)
        self.assertEqual(severe.aggregate_size_multiplier, Decimal("0.50"))
        self.assertEqual(severe.quantity_risk_budget_usdt, Decimal("25.000"))

        emergency = self.evaluate("10000", "500")
        self.assertFalse(emergency.allowed)
        self.assertEqual(emergency.reason, "AGGREGATE_OPEN_RISK_EMERGENCY_LOCK")

    def test_near_emergency_headroom_caps_scaled_budget_without_locking_early(self):
        result = self.evaluate("10000", "490")
        self.assertTrue(result.allowed)
        self.assertEqual(result.aggregate_size_multiplier, Decimal("0.50"))
        self.assertEqual(result.quantity_risk_budget_usdt, Decimal("10.00"))

    def test_daily_drawdown_soft_scales_then_emergency_locks(self):
        self.evaluate("10000")
        soft = self.evaluate("9900")
        self.assertEqual(soft.size_multiplier, Decimal("0.75"))
        half = self.evaluate("9800")
        self.assertEqual(half.size_multiplier, Decimal("0.50"))
        quarter = self.evaluate("9600")
        self.assertTrue(quarter.allowed)
        self.assertEqual(quarter.size_multiplier, Decimal("0.25"))
        locked = self.evaluate("9200")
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
