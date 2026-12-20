"""Tests for the durable fail-closed live kill switch."""
import os
import tempfile
import unittest
from unittest.mock import patch

from app.live_kill_switch import (
    DurableLiveKillSwitch,
    KillSwitchUnavailable,
    live_execution_must_be_blocked,
)


class DurableLiveKillSwitchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp.name, "samer.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def test_initial_state_is_stopped(self):
        with patch.dict(os.environ, {"SAMER_LIVE_TRADING_ENABLED": "false"}):
            switch = DurableLiveKillSwitch(self.path)
        self.assertTrue(switch.status()["stopped"])
        self.assertEqual(switch.status()["reason"], "INITIAL_FAIL_CLOSED")

    def test_live_opt_in_arms_only_initial_fail_closed_state(self):
        with patch.dict(os.environ, {"SAMER_LIVE_TRADING_ENABLED": "true"}):
            switch = DurableLiveKillSwitch(self.path)
        self.assertFalse(switch.status()["stopped"])
        self.assertEqual(switch.status()["reason"], "OPERATOR_ARMED_BY_ENV")
        switch.stop("MANUAL_EMERGENCY_STOP")
        with patch.dict(os.environ, {"SAMER_LIVE_TRADING_ENABLED": "true"}):
            restarted = DurableLiveKillSwitch(self.path)
        self.assertTrue(restarted.status()["stopped"])
        self.assertEqual(restarted.status()["reason"], "MANUAL_EMERGENCY_STOP")

    def test_stop_is_durable_and_reason_is_sanitized(self):
        switch = DurableLiveKillSwitch(self.path)
        result = switch.stop("OPERATOR_REQUEST")
        self.assertTrue(result["stopped"])
        self.assertEqual(result["reason"], "OPERATOR_REQUEST")
        self.assertTrue(DurableLiveKillSwitch(self.path).status()["stopped"])

    def test_start_is_durable_and_reason_is_sanitized(self):
        switch = DurableLiveKillSwitch(self.path)
        self.assertTrue(switch.status()["stopped"])
        result = switch.start("OPERATOR_ARMED")
        self.assertFalse(result["stopped"])
        self.assertEqual(result["reason"], "OPERATOR_ARMED")
        self.assertFalse(DurableLiveKillSwitch(self.path).status()["stopped"])

    def test_missing_storage_fails_closed(self):
        self.assertTrue(live_execution_must_be_blocked())

    def test_missing_storage_cannot_be_initialized(self):
        with self.assertRaisesRegex(KillSwitchUnavailable, "persistent_storage_not_configured"):
            DurableLiveKillSwitch("")


if __name__ == "__main__":
    unittest.main()
