import unittest
from decimal import Decimal

from app.live_signal_bridge import LiveSignalPreflightError, _signal_exit_levels
from app.strategy_exit_geometry import resolve_strategy_exit_geometry


class FifteenMinutePreflightTargetTests(unittest.TestCase):
    def signal(self, *, horizon=60, side="LONG", target_price="50500", take_profit="52000"):
        geometry = resolve_strategy_exit_geometry("NEAR-SWAP-USDT", "BREAKOUT", require_live_eligible=False)
        return {
            "symbol": "NEAR-SWAP-USDT",
            "strategy_id": "BREAKOUT",
            "expected_horizon_minutes": horizon,
            "exit_geometry": geometry,
            "stop_loss": "49950",
            "take_profit": take_profit,
            "atr": "40",
            "trade_objective": {
                "policy_version": "samer-60m-aggregate-objective-v1",
                "status": "MULTI_HORIZON_EDGE_PRESENT",
                "side": side,
                "horizon_minutes": 60,
                "expected_move_atr": 0.5,
                "atr_horizon": 40,
                "target_price": target_price,
            },
        }

    def test_unregistered_15m_target_cannot_enter_live_preflight(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "strategy_exit_geometry_not_oos_qualified"):
            _signal_exit_levels(
                {
                    "symbol": "BTC-SWAP-USDT",
                    "strategy_id": "TREND_FOLLOWING",
                    "expected_horizon_minutes": 15,
                    "trade_objective": {
                        "policy_version": "samer-15m-net-objective-v1",
                        "status": "15M_EDGE_PRESENT",
                        "side": "LONG",
                        "horizon_minutes": 15,
                        "expected_move_atr": 0.5,
                        "target_price": 101.5,
                    },
                },
                side="LONG", entry=Decimal("100"),
            )

    def test_rejects_mismatched_horizon_and_direction(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_trade_objective_horizon"):
            _signal_exit_levels(
                self.signal(horizon=20), side="LONG", entry=Decimal("50000"), require_live_eligible=False
            )
        wrong_side = self.signal(side="LONG", target_price="49900")
        with self.assertRaisesRegex(LiveSignalPreflightError, "invalid_strategy_exit_geometry"):
            _signal_exit_levels(wrong_side, side="LONG", entry=Decimal("50000"), require_live_eligible=False)

    def test_rejects_take_profit_that_differs_from_registered_geometry(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "strategy_exit_prices_do_not_match_registered_geometry"):
            _signal_exit_levels(
                self.signal(take_profit="51000"),
                side="LONG", entry=Decimal("50000"), require_live_eligible=False,
            )

    def test_rejects_missing_or_weak_objective(self):
        signal = self.signal()
        signal["trade_objective"] = {"status": "WEAK_15M_DIRECTIONAL_EDGE"}
        with self.assertRaisesRegex(LiveSignalPreflightError, "strategy_exit_objective_mismatch"):
            _signal_exit_levels(signal, side="LONG", entry=Decimal("50000"), require_live_eligible=False)

    def test_legacy_callers_without_registered_geometry_are_rejected(self):
        with self.assertRaisesRegex(LiveSignalPreflightError, "strategy_exit_geometry_not_oos_qualified"):
            _signal_exit_levels(
                {}, side="LONG", entry=Decimal("100")
            )


if __name__ == "__main__":
    unittest.main()
