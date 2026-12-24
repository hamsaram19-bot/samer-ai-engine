import unittest
from decimal import Decimal

from app.live_signal_bridge import LiveSignalPreflightError, _signal_take_profit


class FifteenMinutePreflightTargetTests(unittest.TestCase):
    def objective(self, side="LONG", move_atr="0.5", target_price="101.5"):
        return {
            "policy_version": "samer-15m-net-objective-v1",
            "status": "15M_EDGE_PRESENT",
            "side": side,
            "horizon_minutes": 15,
            "expected_move_atr": move_atr,
            "target_price": target_price,
        }

    def test_uses_validated_15m_target(self):
        target = _signal_take_profit({
            "take_profit": "101.5",
            "expected_horizon_minutes": 15,
            "trade_objective": self.objective(),
        }, side="LONG", entry=Decimal("100"), distance=Decimal("2"))
        self.assertEqual(target, Decimal("101.5"))

    def test_rejects_mismatched_horizon_and_direction(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_trade_objective_horizon"):
            _signal_take_profit({
                "take_profit": "101", "expected_horizon_minutes": 20,
                "trade_objective": self.objective(),
            }, side="LONG", entry=Decimal("100"), distance=Decimal("2"))
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_15m_take_profit_direction"):
            _signal_take_profit({
                "take_profit": "99", "expected_horizon_minutes": 15,
                "trade_objective": self.objective(target_price="99"),
            }, side="LONG", entry=Decimal("100"), distance=Decimal("2"))

    def test_rejects_take_profit_that_differs_from_objective_target(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "15m_take_profit_objective_target_mismatch"):
            _signal_take_profit({
                "take_profit": "102",
                "expected_horizon_minutes": 15,
                "trade_objective": self.objective(),
            }, side="LONG", entry=Decimal("100"), distance=Decimal("2"))

    def test_rejects_missing_or_weak_objective(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "15m_trade_objective_not_favorable"):
            _signal_take_profit({
                "take_profit": "101", "expected_horizon_minutes": 15,
                "trade_objective": {"status": "WEAK_15M_DIRECTIONAL_EDGE"},
            }, side="LONG", entry=Decimal("100"), distance=Decimal("2"))

    def test_legacy_callers_without_15m_objective_are_rejected(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_trade_objective_horizon"):
            _signal_take_profit(
                {}, side="LONG", entry=Decimal("100"), distance=Decimal("2")
            )


if __name__ == "__main__":
    unittest.main()
