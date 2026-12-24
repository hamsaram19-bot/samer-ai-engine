import asyncio
import unittest
from unittest.mock import patch

from app import main
from app.adaptive_risk_policy import risk_policy_report


class LiveStatusRiskPolicyTests(unittest.TestCase):
    def test_status_uses_canonical_live_risk_policy_and_numeric_legacy_fields(self):
        with patch.object(main, "_live_strategy_execution_enabled", return_value=True), patch.object(
            main, "live_trading_readiness_report", return_value={"ready_for_live_trading": True}
        ):
            result = asyncio.run(main.status())
        risk = result["risk"]
        canonical = risk_policy_report()
        self.assertEqual(risk["policy_version"], canonical["policy_version"])
        self.assertEqual(risk["per_trade_risk_pct"], canonical["per_trade_risk_pct"])
        self.assertEqual(risk["portfolio_open_risk_soft_target_pct"], float(canonical["portfolio_open_risk_soft_target_pct"]))
        self.assertEqual(
            risk["aggregate_risk_size_scaling_pct"],
            {key: float(value) for key, value in canonical["aggregate_risk_size_scaling_pct"].items()},
        )
        self.assertEqual(risk["per_trade_pct"], 0.5)
        self.assertEqual(risk["portfolio_open_risk_cap_pct"], 5.0)
        self.assertIsInstance(risk["daily_drawdown_soft_reduction_pct"], float)
        self.assertIsInstance(risk["peak_drawdown_entry_lock_pct"], float)
        self.assertIn("live_outcome_sync_worker_running", result["learning"])
        self.assertIn("live_outcome_sync_health", result["learning"])
        self.assertIn("cycle_in_progress", result["learning"]["live_outcome_sync_health"])
        self.assertIn("last_cycle_completed_at", result["learning"]["live_outcome_sync_health"])


if __name__ == "__main__":
    unittest.main()
