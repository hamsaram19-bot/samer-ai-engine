import unittest
from unittest.mock import patch

from fastapi import HTTPException, Response

from app import live_execution as gates
from app import toobit_live_adapter as adapter
from app import main


class LiveReleaseGateTests(unittest.TestCase):
    def test_live_submission_requires_implemented_order_path(self):
        names = ("LIVE_SUBMISSION_IMPLEMENTED", "LIVE_RISK_CONTROLS_ENFORCED")
        with patch.multiple(gates, **{name: True for name in names}):
            self.assertTrue(gates.live_release_gates_satisfied())
            for missing in names:
                with patch.object(gates, missing, False):
                    self.assertFalse(gates.live_release_gates_satisfied())

    def test_live_route_risk_controls_are_enforced_by_default(self):
        self.assertTrue(gates.LIVE_RISK_CONTROLS_ENFORCED)
        self.assertTrue(gates.live_release_gates_satisfied())

    def test_live_route_remains_blocked_until_risk_controls_are_integrated(self):
        with patch.object(gates, "LIVE_SUBMISSION_IMPLEMENTED", True):
            with patch.object(gates, "LIVE_RISK_CONTROLS_ENFORCED", False):
                self.assertFalse(gates.live_release_gates_satisfied())


class LiveOrderRouteGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_order_route_rejects_when_environment_flag_is_disabled(self):
        with (
            patch.dict("os.environ", {"SAMER_LIVE_TRADING_ENABLED": "false"}),
            patch.object(adapter, "_authorize"),
            patch.object(adapter, "live_execution_must_be_blocked", return_value=False),
            patch.object(adapter, "live_release_gates_satisfied", return_value=True),
            patch.object(adapter, "_credentials") as credentials,
        ):
            with self.assertRaises(HTTPException) as raised:
                await adapter.submit_toobit_live_order(
                    Response(), intent={}, authorization=None
                )
        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn("SAMER_LIVE_TRADING_ENABLED", raised.exception.detail)
        credentials.assert_not_called()

    async def test_order_route_rejects_before_credentials_or_exchange(self):
        with (
            patch.object(adapter, "_authorize"),
            patch.object(adapter, "live_execution_must_be_blocked", return_value=False),
            patch.object(adapter, "live_release_gates_satisfied", return_value=False),
            patch.object(adapter, "_credentials") as credentials,
        ):
            with self.assertRaises(HTTPException) as raised:
                await adapter.submit_toobit_live_order(
                    Response(), intent={}, authorization=None
                )
        self.assertEqual(raised.exception.status_code, 503)
        credentials.assert_not_called()



class LiveKillSwitchArmGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_kill_switch_cannot_be_armed_while_live_flag_is_disabled(self):
        with (
            patch.dict("os.environ", {"SAMER_LIVE_TRADING_ENABLED": "false"}),
            patch.object(main, "_require_internal_admin"),
            patch.object(main, "DurableLiveKillSwitch") as switch,
        ):
            with self.assertRaises(HTTPException) as raised:
                await main.live_kill_switch_start(authorization=None, reason="test")
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(raised.exception.detail, "live_trading_environment_disabled")
        switch.assert_not_called()

    async def test_kill_switch_can_be_rearmed_after_explicit_opt_in(self):
        with (
            patch.dict("os.environ", {"SAMER_LIVE_TRADING_ENABLED": "true"}, clear=True),
            patch.object(main, "_require_internal_admin"),
            patch.object(main, "live_release_gates_satisfied", return_value=True),
            patch.object(main, "DurableLiveKillSwitch") as switch,
        ):
            switch.return_value.start.return_value = {"stopped": False, "reason": "OPERATOR_ARMED"}
            result = await main.live_kill_switch_start(authorization=None, reason="test")
        self.assertEqual(result["status"], "armed")
        self.assertFalse(result["stopped"])
        switch.return_value.start.assert_called_once_with("test")



class LiveStrategyModeGateTests(unittest.TestCase):
    def test_strategy_loop_stays_in_paper_when_live_risk_gate_is_missing(self):
        with (
            patch.dict("os.environ", {"SAMER_LIVE_TRADING_ENABLED": "true"}, clear=True),
            patch.object(main, "live_release_gates_satisfied", return_value=False),
        ):
            self.assertFalse(main._live_strategy_execution_enabled())

    def test_strategy_loop_requires_explicit_flag_and_all_runtime_readiness_checks(self):
        with (
            patch.dict("os.environ", {"SAMER_LIVE_TRADING_ENABLED": "true"}, clear=True),
            patch.object(main, "live_release_gates_satisfied", return_value=True),
            patch.object(main, "live_trading_readiness_report", return_value={"ready_for_live_trading": True}),
        ):
            self.assertTrue(main._live_strategy_execution_enabled())

    def test_strategy_loop_stays_in_paper_when_runtime_readiness_is_incomplete(self):
        with (
            patch.dict("os.environ", {"SAMER_LIVE_TRADING_ENABLED": "true"}, clear=True),
            patch.object(main, "live_release_gates_satisfied", return_value=True),
            patch.object(main, "live_trading_readiness_report", return_value={"ready_for_live_trading": False}),
        ):
            self.assertFalse(main._live_strategy_execution_enabled())


if __name__ == "__main__":
    unittest.main()
