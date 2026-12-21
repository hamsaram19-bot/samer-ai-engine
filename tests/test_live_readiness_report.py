import os
import unittest
from unittest.mock import patch

from app import main


class LiveReadinessReportTests(unittest.TestCase):
    def test_report_exposes_fail_closed_execution_gates(self):
        switch = patch.object(main, "DurableLiveKillSwitch")
        mocked_switch = switch.start()
        self.addCleanup(switch.stop)
        mocked_switch.return_value.status.return_value = {"stopped": True, "reason": "INITIAL_FAIL_CLOSED"}

        with patch.dict(os.environ, {
            "TOOBIT_API_KEY": "readonly-key",
            "TOOBIT_API_SECRET": "readonly-secret",
            "TOOBIT_LIVE_API_KEY": "",
            "TOOBIT_LIVE_API_SECRET": "",
            "SAMER_INTERNAL_API_TOKEN": "configured-internal-token",
            "SAMER_SQLITE_PATH": "/tmp/samer-readiness-test.sqlite3",
        }, clear=False):
            report = main.live_trading_readiness_report()

        self.assertFalse(report["ready_for_live_trading"])
        self.assertFalse(report["live_trading_enabled"])
        self.assertTrue(report["checks"]["kill_switch_storage_available"])
        self.assertTrue(report["checks"]["kill_switch_stopped"])
        self.assertTrue(report["checks"]["live_submission_implemented"])
        self.assertTrue(report["checks"]["live_risk_controls_enforced"])
        self.assertNotIn("LIVE_RISK_CONTROLS_ENFORCED", {item["code"] for item in report["blockers"]})
        self.assertTrue(report["checks"]["live_strategy_loop_wired"])
        self.assertFalse(report["checks"]["live_trading_environment_enabled"])
        self.assertFalse(report["checks"]["live_exchange_api_key_present"])
        self.assertFalse(report["checks"]["live_exchange_api_secret_present"])
        self.assertIn("LIVE_TRADE_API_CREDENTIALS_REQUIRED", {item["code"] for item in report["blockers"]})
        blocker_codes = {item["code"] for item in report["blockers"]}
        self.assertIn("LIVE_KILL_SWITCH_STOPPED", blocker_codes)
        self.assertIn("LIVE_TRADING_ENVIRONMENT_ENABLED", blocker_codes)
        self.assertNotIn("TESTNET_CERTIFICATION_MISSING", blocker_codes)
        self.assertNotIn("INDEPENDENT_KILL_SWITCH_CERTIFIED", blocker_codes)
        self.assertNotIn("LIVE_RISK_GATE_CERTIFIED", blocker_codes)


if __name__ == "__main__":
    unittest.main()
