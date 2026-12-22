from decimal import Decimal
import unittest

from app.adaptive_position_management import build_adaptive_position_decision


def decide(**overrides):
    values = {
        "side": "LONG", "entry_price": "100", "mark_price": "102",
        "atr": "1", "current_stop_loss": "98", "current_take_profit": "110",
        "confirmed_trend": "NEUTRAL", "closed_candle_confirmations": 0,
        "trend_strength": "0", "market_data_fresh": True,
    }
    values.update(overrides)
    return build_adaptive_position_decision(**values)


class AdaptiveProfitPolicyTests(unittest.TestCase):
    def test_long_trailing_stop_locks_profit(self):
        result = decide()
        self.assertEqual(result["action"], "UPDATE_PROTECTION")
        self.assertEqual(Decimal(result["stop_loss"]), Decimal("100.5"))
        self.assertTrue(result["must_verify_exchange_readback"])
        self.assertTrue(result["preserve_existing_leg_until_replacement_verified"])

    def test_short_trailing_stop_locks_profit(self):
        result = decide(side="SHORT", entry_price="100", mark_price="98",
                        current_stop_loss="102", current_take_profit="90")
        self.assertEqual(result["action"], "UPDATE_PROTECTION")
        self.assertEqual(Decimal(result["stop_loss"]), Decimal("99.5"))

    def test_long_stop_never_moves_backwards(self):
        result = decide(current_stop_loss="100.8")
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(Decimal(result["stop_loss"]), Decimal("100.8"))

    def test_short_stop_never_moves_backwards(self):
        result = decide(side="SHORT", entry_price="100", mark_price="98",
                        current_stop_loss="99.2", current_take_profit="90")
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(Decimal(result["stop_loss"]), Decimal("99.2"))

    def test_stale_market_data_holds(self):
        result = decide(market_data_fresh=False)
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["reason"], "market_data_stale_or_unverified")

    def test_invalid_protection_geometry_holds(self):
        cases = [
            ("LONG", "102", "102", "110"),
            ("LONG", "102", "98", "101"),
            ("SHORT", "98", "98", "90"),
            ("SHORT", "98", "102", "99"),
        ]
        for side, mark, stop, target in cases:
            with self.subTest(side=side, mark=mark, stop=stop, target=target):
                result = decide(side=side, mark_price=mark,
                                current_stop_loss=stop, current_take_profit=target)
                self.assertEqual(result["action"], "HOLD")
                self.assertEqual(result["reason"], "existing_protection_not_bracketing_live_mark")

    def test_confirmed_opposite_trend_requests_exit_without_reverse_entry(self):
        result = decide(confirmed_trend="SHORT", closed_candle_confirmations=2,
                        trend_strength="0.70")
        self.assertEqual(result["action"], "CLOSE_AND_REEVALUATE")
        self.assertFalse(result["allow_reverse_entry"])

    def test_same_direction_confirmed_trend_only_extends_target(self):
        result = decide(mark_price="109", confirmed_trend="LONG",
                        closed_candle_confirmations=2, trend_strength="0.75")
        self.assertEqual(result["action"], "UPDATE_PROTECTION")
        self.assertGreater(Decimal(result["take_profit"]), Decimal("110"))


if __name__ == "__main__":
    unittest.main()
