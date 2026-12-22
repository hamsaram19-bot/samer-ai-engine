from contextlib import redirect_stdout
from io import StringIO
import unittest
from unittest.mock import patch

from app.live_signal_bridge import _build_financial_advice_safely, _emit_financial_advice_log

from app.financial_advisor import (
    FinancialAdvisorInputError,
    build_financial_advice,
)


class FinancialAdvisorTests(unittest.TestCase):
    def _advice(self, **overrides):
        values = {
            "gross_reward_usdt": "20",
            "net_reward_usdt": "17",
            "net_loss_usdt": "5",
            "entry_fee_usdt": "0.5",
            "target_exit_fee_usdt": "0.7",
            "funding_cost_usdt": "0.3",
            "slippage_rate_each_side": "0.001",
            "available_margin_usdt": "500",
            "required_margin_usdt": "100",
            "equity_usdt": "1000",
            "per_trade_risk_budget_usdt": "10",
            "existing_open_risk_usdt": "5",
            "portfolio_open_risk_limit_pct": "0.03",
            "minimum_net_reward_risk_ratio": "2",
        }
        values.update(overrides)
        return build_financial_advice(**values)

    def test_favorable_advice_is_read_only_and_not_a_win_probability(self):
        result = self._advice()
        self.assertEqual(result["verdict"], "FAVORABLE")
        self.assertTrue(result["advisory_only"])
        self.assertEqual(result["execution_authority"], "NONE")
        self.assertFalse(result["score_is_win_probability"])
        self.assertEqual(result["net_reward_risk_ratio"], "3.4")
        self.assertEqual(result["entry_fee_usdt"], "0.5")
        self.assertEqual(result["funding_cost_usdt"], "0.3")

    def test_adverse_funding_is_flagged(self):
        result = self._advice(funding_cost_usdt="5")
        self.assertEqual(result["verdict"], "CAUTION")
        self.assertIn("adverse_funding_consumes_material_reward", result["concerns"])

    def test_margin_headroom_is_flagged(self):
        result = self._advice(available_margin_usdt="105", required_margin_usdt="100")
        self.assertEqual(result["verdict"], "CAUTION")
        self.assertIn("limited_available_margin_headroom", result["concerns"])

    def test_net_reward_risk_below_policy_floor_is_caution(self):
        result = self._advice(net_reward_usdt="8", net_loss_usdt="5")
        self.assertEqual(result["verdict"], "CAUTION")
        self.assertIn("net_reward_risk_below_advisory_reference", result["concerns"])

    def test_net_reward_risk_is_advisory_when_no_floor_is_supplied(self):
        result = self._advice(
            net_reward_usdt="8",
            net_loss_usdt="5",
            per_trade_risk_budget_usdt=None,
            portfolio_open_risk_limit_pct=None,
            minimum_net_reward_risk_ratio=None,
        )
        self.assertEqual(result["verdict"], "FAVORABLE")
        self.assertIsNone(result["minimum_net_reward_risk_ratio"])
        self.assertIsNone(result["risk_budget_headroom_usdt"])
        self.assertIsNone(result["portfolio_risk_headroom_usdt"])

    def test_single_position_notional_limit_is_flagged(self):
        result = self._advice(
            notional_usdt="600",
            single_position_notional_limit_usdt="500",
        )
        self.assertEqual(result["verdict"], "CAUTION")
        self.assertIn("single_position_notional_limit_exceeded", result["concerns"])
        self.assertEqual(result["single_position_notional_headroom_usdt"], "-100")

    def test_invalid_or_non_finite_inputs_fail_closed(self):
        for value in (None, "NaN", "Infinity", True):
            with self.subTest(value=value):
                with self.assertRaises(FinancialAdvisorInputError):
                    self._advice(net_reward_usdt=value)

    def test_advisor_does_not_claim_guaranteed_profit(self):
        result = self._advice()
        self.assertTrue(any("No win probability" in item for item in result["limitations"]))
        self.assertEqual(result["execution_authority"], "NONE")

    def test_advisory_log_is_emitted_to_stdout_for_railway_capture(self):
        output = StringIO()
        with redirect_stdout(output):
            _emit_financial_advice_log("LIVE_FINANCIAL_ADVICE_TEST")
        self.assertIn("LIVE_FINANCIAL_ADVICE_TEST", output.getvalue())

    def test_advisor_failure_is_non_blocking_and_returns_no_opinion(self):
        with patch("app.live_signal_bridge.build_financial_advice", side_effect=RuntimeError("advisor unavailable")):
            result = _build_financial_advice_safely(net_reward_usdt="17")
        self.assertEqual(result, {})

    def test_advisor_is_best_effort_and_has_no_execution_authority(self):
        result = _build_financial_advice_safely(**{
            "gross_reward_usdt": "20", "net_reward_usdt": "17", "net_loss_usdt": "5",
            "entry_fee_usdt": "0.5", "target_exit_fee_usdt": "0.7",
            "funding_cost_usdt": "0.3", "slippage_rate_each_side": "0.001",
            "available_margin_usdt": "500", "required_margin_usdt": "100",
            "equity_usdt": "1000", "per_trade_risk_budget_usdt": "10",
            "existing_open_risk_usdt": "5", "portfolio_open_risk_limit_pct": "0.03",
            "minimum_net_reward_risk_ratio": "2",
        })
        self.assertTrue(result["advisory_only"])
        self.assertEqual(result["execution_authority"], "NONE")


if __name__ == "__main__":
    unittest.main()
