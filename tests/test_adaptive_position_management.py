from decimal import Decimal
import unittest

from app.adaptive_position_management import build_adaptive_position_decision


class AdaptivePositionManagementTests(unittest.TestCase):
    def test_stale_market_data_never_changes_position(self):
        result = build_adaptive_position_decision(
            side="LONG", entry_price="100", mark_price="103", atr="2",
            current_stop_loss="98", current_take_profit="106",
            confirmed_trend="SHORT", closed_candle_confirmations=3,
            trend_strength="0.9", market_data_fresh=False,
        )
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["reason"], "market_data_stale_or_unverified")

    def test_opposite_trend_requires_two_closed_candles_and_strength(self):
        args = dict(
            side="LONG", entry_price="100", mark_price="99", atr="2",
            current_stop_loss="97", current_take_profit="104",
            confirmed_trend="SHORT", trend_strength="0.8",
            market_data_fresh=True,
        )
        self.assertEqual(build_adaptive_position_decision(
            **args, closed_candle_confirmations=1
        )["action"], "HOLD")
        result = build_adaptive_position_decision(
            **args, closed_candle_confirmations=2
        )
        self.assertEqual(result["action"], "CLOSE_AND_REEVALUATE")
        self.assertFalse(result["allow_reverse_entry"])

    def test_long_stop_only_tightens_and_never_moves_backwards(self):
        result = build_adaptive_position_decision(
            side="LONG", entry_price="100", mark_price="104", atr="2",
            current_stop_loss="99", current_take_profit="110",
            confirmed_trend="NEUTRAL", closed_candle_confirmations=0,
            market_data_fresh=True,
        )
        self.assertEqual(result["action"], "UPDATE_PROTECTION")
        self.assertGreaterEqual(Decimal(result["stop_loss"]), Decimal("99"))
        self.assertEqual(result["stop_loss"], "101")

    def test_short_trailing_stop_tightens_in_favorable_direction(self):
        result = build_adaptive_position_decision(
            side="SHORT", entry_price="100", mark_price="95", atr="2",
            current_stop_loss="104", current_take_profit="90",
            market_data_fresh=True,
        )
        self.assertEqual(result["action"], "UPDATE_PROTECTION")
        self.assertLessEqual(Decimal(result["stop_loss"]), Decimal("98"))
        self.assertTrue(result["must_verify_exchange_readback"])

    def test_invalid_side_and_prices_fail_closed(self):
        with self.assertRaises(ValueError):
            build_adaptive_position_decision(
                side="BUY", entry_price="100", mark_price="99", atr="2"
            )
        with self.assertRaises(ValueError):
            build_adaptive_position_decision(
                side="LONG", entry_price="100", mark_price="-1", atr="2"
            )

    def test_confirmed_same_direction_trend_can_extend_tp_only_favorably(self):
        result = build_adaptive_position_decision(
            side="LONG", entry_price="100", mark_price="104", atr="1",
            current_stop_loss="102", current_take_profit="105",
            confirmed_trend="LONG", closed_candle_confirmations=2,
            trend_strength="0.8", market_data_fresh=True,
        )
        self.assertEqual(result["action"], "UPDATE_PROTECTION")
        self.assertGreaterEqual(Decimal(result["take_profit"]), Decimal("105"))

    def test_long_invalid_existing_protection_geometry_fails_closed(self):
        result = build_adaptive_position_decision(
            side="LONG", entry_price="100", mark_price="105", atr="2",
            current_stop_loss="106", current_take_profit="110",
            confirmed_trend="LONG", closed_candle_confirmations=2,
            trend_strength="0.9", market_data_fresh=True,
        )
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["reason"], "existing_protection_not_bracketing_live_mark")

    def test_short_invalid_existing_target_geometry_fails_closed(self):
        result = build_adaptive_position_decision(
            side="SHORT", entry_price="100", mark_price="95", atr="2",
            current_stop_loss="102", current_take_profit="96",
            confirmed_trend="SHORT", closed_candle_confirmations=2,
            trend_strength="0.9", market_data_fresh=True,
        )
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["reason"], "existing_protection_not_bracketing_live_mark")

    def test_invalid_strength_and_boolean_confirmation_fail_closed(self):
        for strength in ("not-a-number", "NaN", "1.1"):
            with self.subTest(strength=strength), self.assertRaises(ValueError):
                build_adaptive_position_decision(
                    side="LONG", entry_price="100", mark_price="103", atr="2",
                    trend_strength=strength, market_data_fresh=True,
                )
        with self.assertRaises(ValueError):
            build_adaptive_position_decision(
                side="LONG", entry_price="100", mark_price="103", atr="2",
                closed_candle_confirmations=True, market_data_fresh=True,
            )


if __name__ == "__main__":
    unittest.main()
