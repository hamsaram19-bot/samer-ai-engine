import unittest

from app.strategy_exit_geometry import (
    EXIT_GEOMETRY_CANDIDATES,
    build_strategy_exit_prices,
    resolve_strategy_exit_geometry,
    validate_signal_exit_geometry,
)


class StrategyExitGeometryTests(unittest.TestCase):
    def test_only_exact_oos_qualified_symbol_strategy_pairs_resolve(self):
        self.assertIsNone(resolve_strategy_exit_geometry("BTC-SWAP-USDT", "TREND_FOLLOWING"))
        self.assertIsNone(resolve_strategy_exit_geometry("NEAR-SWAP-USDT", "TREND_FOLLOWING"))
        self.assertIsNone(resolve_strategy_exit_geometry("NEAR-SWAP-USDT", "BREAKOUT", require_live_eligible=False))
        self.assertIsNone(resolve_strategy_exit_geometry("UNKNOWN-SWAP-USDT", "BREAKOUT"))
        geometry = resolve_strategy_exit_geometry("NEAR-SWAP-USDT", "BREAKOUT", require_live_eligible=False)
        self.assertEqual(geometry["target_horizon_minutes"], 60)
        self.assertEqual(geometry["stop_atr"], 0.5)
        self.assertEqual(geometry["target_multiplier"], 4.0)
        self.assertIsNone(geometry["max_holding_candles"])
        self.assertTrue(geometry["geometry_id"].endswith("|NO_TIME_EXIT|OOS_V2"))

    def test_long_and_short_levels_match_shadow_geometry_formula(self):
        geometry = resolve_strategy_exit_geometry("NEAR-SWAP-USDT", "BREAKOUT", require_live_eligible=False)
        long_objective = {
            "status": "MULTI_HORIZON_EDGE_PRESENT",
            "side": "LONG",
            "horizon_minutes": 60,
            "target_price": 101.0,
            "atr_horizon": 1.0,
        }
        long_levels = build_strategy_exit_prices(
            side="LONG", entry_price=100.0,
            objective=long_objective, geometry=geometry,
        )
        self.assertEqual(long_levels["stop_loss"], 99.5)
        self.assertEqual(long_levels["take_profit"], 104.0)

        short_objective = {
            "status": "MULTI_HORIZON_EDGE_PRESENT",
            "side": "SHORT",
            "horizon_minutes": 60,
            "target_price": 99.0,
            "atr_horizon": 1.0,
        }
        short_levels = build_strategy_exit_prices(
            side="SHORT", entry_price=100.0,
            objective=short_objective, geometry=geometry,
        )
        self.assertEqual(short_levels["stop_loss"], 100.5)
        self.assertEqual(short_levels["take_profit"], 96.0)

    def test_wrong_side_target_fails_closed(self):
        geometry = resolve_strategy_exit_geometry("NEAR-SWAP-USDT", "BREAKOUT", require_live_eligible=False)
        with self.assertRaisesRegex(ValueError, "target_wrong_side"):
            build_strategy_exit_prices(
                side="LONG", entry_price=100.0,
                objective={
                    "status": "MULTI_HORIZON_EDGE_PRESENT",
                    "side": "LONG", "horizon_minutes": 60,
                    "target_price": 99.0, "atr_horizon": 1.0,
                },
                geometry=geometry,
            )

    def test_signal_geometry_must_match_registered_candidate_exactly(self):
        geometry = resolve_strategy_exit_geometry("NEAR-SWAP-USDT", "BREAKOUT", require_live_eligible=False)
        self.assertEqual(
            validate_signal_exit_geometry("NEAR-SWAP-USDT", "BREAKOUT", geometry, require_live_eligible=False),
            geometry,
        )
        altered = {**geometry, "target_multiplier": 3.0}
        with self.assertRaisesRegex(ValueError, "geometry_mismatch"):
            validate_signal_exit_geometry("NEAR-SWAP-USDT", "BREAKOUT", altered, require_live_eligible=False)

    def test_registry_contains_only_active_oos_symbols(self):
        self.assertEqual(
            {symbol for symbol, candidates in EXIT_GEOMETRY_CANDIDATES.items() if candidates},
            {"DOGE-SWAP-USDT", "CATI-SWAP-USDT", "NEAR-SWAP-USDT"},
        )


if __name__ == "__main__":
    unittest.main()
