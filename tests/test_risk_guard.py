import unittest
from decimal import Decimal

from app.risk_guard import (
    RiskRejected, RiskSnapshot, evaluate_order_risk, require_risk_approval,
)


def snapshot(**overrides):
    values = dict(
        equity="10000",
        available_margin="1000",
        daily_realized_pnl="0",
        portfolio_open_risk="0",
        snapshot_age_seconds="1",
        kill_switch_state_verified=True,
        kill_switch_active=False,
    )
    values.update(overrides)
    return RiskSnapshot(**values)


class RiskGuardTests(unittest.TestCase):
    def test_valid_small_long_passes_math_only(self):
        result = evaluate_order_risk(
            side="BUY", quantity="1", entry_price="100",
            stop_price="99", leverage="2", snapshot=snapshot(),
        )
        self.assertTrue(result.approved)
        self.assertEqual(result.risk_amount, "1")
        self.assertEqual(result.required_margin, "50")

    def test_toobit_contract_multiplier_scales_notional_risk_and_margin(self):
        result = evaluate_order_risk(
            side="BUY", quantity="10", entry_price="100",
            stop_price="99", leverage="2", snapshot=snapshot(),
            contract_multiplier="0.001",
        )
        self.assertTrue(result.approved)
        self.assertEqual(result.notional, "1.000")
        self.assertEqual(result.risk_amount, "0.010")
        self.assertEqual(result.required_margin, "0.500")

    def test_valid_small_short_passes_math_only(self):
        result = evaluate_order_risk(
            side="SELL", quantity="1", entry_price="100",
            stop_price="101", leverage="2", snapshot=snapshot(),
        )
        self.assertTrue(result.approved)

    def test_unverified_or_active_kill_switch_blocks(self):
        for state in (
            snapshot(kill_switch_state_verified=False),
            snapshot(kill_switch_active=True),
        ):
            result = evaluate_order_risk(
                side="BUY", quantity="1", entry_price="100",
                stop_price="99", leverage="2", snapshot=state,
            )
            self.assertFalse(result.approved)
            self.assertTrue(any("kill_switch" in r for r in result.reasons))

    def test_stale_snapshot_blocks(self):
        result = evaluate_order_risk(
            side="BUY", quantity="1", entry_price="100",
            stop_price="99", leverage="2",
            snapshot=snapshot(snapshot_age_seconds="5.01"),
        )
        self.assertIn("account_snapshot_stale", result.reasons)

    def test_exchange_configured_symbol_leverage_can_be_used_as_policy_ceiling(self):
        result = evaluate_order_risk(
            side="BUY", quantity="1", entry_price="100",
            stop_price="99", leverage="20", snapshot=snapshot(),
            policy=__import__("app.risk_guard", fromlist=["RiskPolicy"]).RiskPolicy(
                max_leverage=Decimal("20")
            ),
        )
        self.assertTrue(result.approved)

    def test_explicit_leverage_limit_blocks_but_default_has_no_local_ceiling(self):
        result = evaluate_order_risk(
            side="BUY", quantity="20", entry_price="100",
            stop_price="99", leverage="4", snapshot=snapshot(),
            policy=__import__("app.risk_guard", fromlist=["RiskPolicy"]).RiskPolicy(
                max_leverage=Decimal("3")
            ),
        )
        self.assertIn("leverage_limit_exceeded", result.reasons)
        no_static_caps = evaluate_order_risk(
            side="BUY", quantity="20", entry_price="100",
            stop_price="99", leverage="20", snapshot=snapshot(),
            policy=__import__("app.risk_guard", fromlist=["RiskPolicy"]).RiskPolicy(
                per_trade_risk_pct=None,
                portfolio_open_risk_pct=None,
                daily_loss_limit_pct=None,
                max_leverage=None,
                max_single_position_notional_pct=None,
            ),
        )
        self.assertTrue(no_static_caps.approved)

    def test_per_trade_and_portfolio_caps_are_disabled_when_policy_is_none(self):
        result = evaluate_order_risk(
            side="BUY", quantity="60", entry_price="100",
            stop_price="99", leverage="2",
            snapshot=snapshot(portfolio_open_risk="100", available_margin="5000"),
            policy=__import__("app.risk_guard", fromlist=["RiskPolicy"]).RiskPolicy(
                per_trade_risk_pct=None,
                portfolio_open_risk_pct=None,
                daily_loss_limit_pct=None,
                max_leverage=None,
                max_single_position_notional_pct=None,
            ),
        )
        self.assertTrue(result.approved)

    def test_live_policy_can_disable_local_caps_but_keeps_margin_and_kill_switch(self):
        policy = __import__("app.risk_guard", fromlist=["RiskPolicy"]).RiskPolicy(
            per_trade_risk_pct=None,
            portfolio_open_risk_pct=None,
            max_single_position_notional_pct=None,
            daily_loss_limit_pct=None,
            max_leverage=Decimal("2"),
        )
        approved = evaluate_order_risk(
            side="BUY", quantity="10", entry_price="100",
            stop_price="99", leverage="2", snapshot=snapshot(),
            policy=policy,
        )
        self.assertTrue(approved.approved)
        insufficient = evaluate_order_risk(
            side="BUY", quantity="60", entry_price="100",
            stop_price="99", leverage="2",
            snapshot=snapshot(available_margin="100"),
            policy=policy,
        )
        self.assertIn("insufficient_available_margin", insufficient.reasons)

    def test_daily_loss_lock_blocks(self):
        result = evaluate_order_risk(
            side="BUY", quantity="1", entry_price="100",
            stop_price="99", leverage="2",
            snapshot=snapshot(daily_realized_pnl="-200"),
        )
        self.assertIn("daily_loss_lock_active", result.reasons)

    def test_daily_loss_lock_can_be_explicitly_disabled_without_disabling_other_guards(self):
        result = evaluate_order_risk(
            side="BUY", quantity="1", entry_price="100",
            stop_price="99", leverage="2",
            snapshot=snapshot(daily_realized_pnl="-5000"),
            policy=__import__("app.risk_guard", fromlist=["RiskPolicy"]).RiskPolicy(
                daily_loss_limit_pct=None
            ),
        )
        self.assertTrue(result.approved)

    def test_insufficient_margin_blocks(self):
        result = evaluate_order_risk(
            side="BUY", quantity="1", entry_price="100",
            stop_price="99", leverage="2",
            snapshot=snapshot(available_margin="49"),
        )
        self.assertIn("insufficient_available_margin", result.reasons)

    def test_wrong_side_stop_rejected(self):
        with self.assertRaisesRegex(RiskRejected, "long_stop_must_be_below_entry"):
            evaluate_order_risk(
                side="BUY", quantity="1", entry_price="100",
                stop_price="100", leverage="2", snapshot=snapshot(),
            )

    def test_zero_contract_multiplier_is_rejected(self):
        with self.assertRaisesRegex(RiskRejected, "non_positive_order_or_account_value"):
            evaluate_order_risk(
                side="BUY", quantity="1", entry_price="100",
                stop_price="99", leverage="2", snapshot=snapshot(),
                contract_multiplier="0",
            )

    def test_invalid_inputs_rejected(self):
        with self.assertRaises(RiskRejected):
            evaluate_order_risk(
                side="BUY", quantity="-1", entry_price="100",
                stop_price="99", leverage="2", snapshot=snapshot(),
            )

    def test_require_approval_fails_closed(self):
        with self.assertRaisesRegex(RiskRejected, "kill_switch_state_unverified"):
            require_risk_approval(
                side="BUY", quantity="1", entry_price="100",
                stop_price="99", leverage="2",
                snapshot=snapshot(kill_switch_state_verified=False),
            )


if __name__ == "__main__":
    unittest.main()
