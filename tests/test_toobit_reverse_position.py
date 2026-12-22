import unittest

from app.toobit_reverse_position import (
    ReversePositionPlanError,
    build_toobit_reverse_position_plan,
)


def valid_args(**overrides):
    args = {
        "symbol": "BTC-SWAP-USDT",
        "position_side": "LONG",
        "contracts": "2",
        "available_contracts": "2",
        "account_position_mode": "ONE_WAY",
        "confirmed_trend": "SHORT",
        "closed_candle_confirmations": 2,
        "trend_strength": "0.8",
        "market_data_fresh": True,
        "position_snapshot_fresh": True,
        "protection_verified": True,
        "open_orders_count": 0,
        "staged_profit_state": "NONE",
        "margin_preflight_passed": True,
        "replacement_protection_plan_verified": True,
        "endpoint_supported_for_account_mode": True,
    }
    args.update(overrides)
    return args


class ToobitReversePositionPlanTests(unittest.TestCase):
    def test_valid_snapshot_only_prepares_non_executable_plan(self):
        result = build_toobit_reverse_position_plan(**valid_args())
        self.assertEqual(result["status"], "READY_FOR_SEPARATE_EXECUTION_APPROVAL")
        self.assertEqual(result["reverse_side"], "SHORT")
        self.assertEqual(result["quantity_contracts"], "2")
        self.assertFalse(result["exchange_mutation_performed"])
        self.assertFalse(result["execution_authorized"])
        self.assertTrue(result["requires_new_position_tp_sl_readback"])

    def test_hedge_or_unknown_mode_is_blocked(self):
        for mode in ("HEDGE", "UNKNOWN"):
            with self.subTest(mode=mode):
                result = build_toobit_reverse_position_plan(
                    **valid_args(account_position_mode=mode)
                )
                self.assertEqual(result["status"], "BLOCKED")
                self.assertEqual(
                    result["reason"],
                    "toobit_reverse_endpoint_requires_verified_one_way_mode",
                )

    def test_partial_availability_blocks_reverse(self):
        result = build_toobit_reverse_position_plan(
            **valid_args(available_contracts="1")
        )
        self.assertEqual(result["reason"], "position_not_fully_available")

    def test_any_pending_order_blocks_reverse(self):
        result = build_toobit_reverse_position_plan(
            **valid_args(open_orders_count=1)
        )
        self.assertEqual(result["reason"], "pending_orders_must_be_reconciled")

    def test_staged_profit_lifecycle_blocks_reverse(self):
        result = build_toobit_reverse_position_plan(
            **valid_args(staged_profit_state="ACTIVE")
        )
        self.assertEqual(result["reason"], "staged_profit_lifecycle_not_clear")

    def test_unverified_new_protection_blocks_reverse(self):
        result = build_toobit_reverse_position_plan(
            **valid_args(replacement_protection_plan_verified=False)
        )
        self.assertEqual(result["reason"], "replacement_tp_sl_plan_not_verified")

    def test_unconfirmed_or_stale_opposite_signal_blocks_reverse(self):
        cases = (
            {"closed_candle_confirmations": 1},
            {"trend_strength": "0.69"},
            {"confirmed_trend": "LONG"},
            {"market_data_fresh": False},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                result = build_toobit_reverse_position_plan(**valid_args(**overrides))
                self.assertEqual(result["status"], "BLOCKED")
                self.assertEqual(result["reason"], "opposite_trend_not_confirmed"
                                 if "closed_candle_confirmations" in overrides
                                 or "trend_strength" in overrides
                                 or "confirmed_trend" in overrides
                                 else "market_data_not_fresh")

    def test_margin_and_endpoint_compatibility_are_mandatory(self):
        for overrides, reason in (
            ({"margin_preflight_passed": False}, "reverse_margin_preflight_not_passed"),
            ({"endpoint_supported_for_account_mode": False},
             "reverse_endpoint_not_verified_for_account_mode"),
        ):
            with self.subTest(reason=reason):
                result = build_toobit_reverse_position_plan(**valid_args(**overrides))
                self.assertEqual(result["reason"], reason)

    def test_invalid_identity_and_quantities_raise(self):
        for overrides in (
            {"symbol": "BTCUSDT"},
            {"position_side": "BOTH"},
            {"contracts": "NaN"},
            {"available_contracts": "-1"},
            {"trend_strength": "1.01"},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ReversePositionPlanError):
                build_toobit_reverse_position_plan(**valid_args(**overrides))


if __name__ == "__main__":
    unittest.main()
