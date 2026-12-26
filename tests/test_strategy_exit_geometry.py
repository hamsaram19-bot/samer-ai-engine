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
        self.assertIsNone(resolve_strategy_exit_geometry("DOGE-SWAP-USDT", "TREND_FOLLOWING"))
        self.assertIsNone(resolve_strategy_exit_geometry("ADA-SWAP-USDT", "TREND_FOLLOWING"))
        self.assertIsNone(resolve_strategy_exit_geometry("NEAR-SWAP-USDT", "BREAKOUT"))
        geometry = resolve_strategy_exit_geometry("CATI-SWAP-USDT", "TREND_FOLLOWING")
        self.assertEqual(geometry["target_horizon_minutes"], 15)
        self.assertEqual(geometry["stop_atr"], 0.5)
        self.assertEqual(geometry["target_multiplier"], 4.0)
        self.assertIsNone(geometry["max_holding_candles"])
        self.assertTrue(geometry["geometry_id"].endswith("|NO_TIME_EXIT|OOS_V2"))
        self.assertIsNotNone(resolve_strategy_exit_geometry("ETH-SWAP-USDT", "TREND_FOLLOWING"))
        self.assertIsNotNone(resolve_strategy_exit_geometry("NEAR-SWAP-USDT", "TREND_FOLLOWING"))

    def test_eth_and_near_geometry_match_current_no_time_exit_oos_candidates(self):
        eth = resolve_strategy_exit_geometry("ETH-SWAP-USDT", "TREND_FOLLOWING")
        self.assertEqual(eth["target_horizon_minutes"], 60)
        self.assertEqual(eth["stop_atr"], 0.5)
        self.assertEqual(eth["target_multiplier"], 3.5)
        self.assertIsNone(eth["max_holding_candles"])

        near = resolve_strategy_exit_geometry("NEAR-SWAP-USDT", "TREND_FOLLOWING")
        self.assertEqual(near["target_horizon_minutes"], 15)
        self.assertEqual(near["stop_atr"], 1.0)
        self.assertEqual(near["target_multiplier"], 6.0)
        self.assertIsNone(near["max_holding_candles"])

    def test_long_and_short_levels_match_shadow_geometry_formula(self):
        geometry = resolve_strategy_exit_geometry("CATI-SWAP-USDT", "TREND_FOLLOWING")
        long_objective = {
            "status": "15M_EDGE_PRESENT", "side": "LONG",
            "horizon_minutes": 15, "target_price": 101.0, "atr_15m": 1.0,
        }
        long_levels = build_strategy_exit_prices(
            side="LONG", entry_price=100.0,
            objective=long_objective, geometry=geometry,
        )
        self.assertEqual(long_levels["stop_loss"], 99.5)
        self.assertEqual(long_levels["take_profit"], 104.0)
        short_levels = build_strategy_exit_prices(
            side="SHORT", entry_price=100.0,
            objective={**long_objective, "side": "SHORT", "target_price": 99.0},
            geometry=geometry,
        )
        self.assertEqual(short_levels["stop_loss"], 100.5)
        self.assertEqual(short_levels["take_profit"], 96.0)

    def test_wrong_side_target_fails_closed(self):
        geometry = resolve_strategy_exit_geometry("CATI-SWAP-USDT", "TREND_FOLLOWING")
        with self.assertRaisesRegex(ValueError, "target_wrong_side"):
            build_strategy_exit_prices(
                side="LONG", entry_price=100.0,
                objective={
                    "status": "15M_EDGE_PRESENT", "side": "LONG",
                    "horizon_minutes": 15, "target_price": 99.0, "atr_15m": 1.0,
                },
                geometry=geometry,
            )

    def test_signal_geometry_must_match_registered_candidate_exactly(self):
        geometry = resolve_strategy_exit_geometry("CATI-SWAP-USDT", "TREND_FOLLOWING")
        self.assertEqual(
            validate_signal_exit_geometry("CATI-SWAP-USDT", "TREND_FOLLOWING", geometry),
            geometry,
        )
        altered = {**geometry, "target_multiplier": 3.0}
        with self.assertRaisesRegex(ValueError, "geometry_mismatch"):
            validate_signal_exit_geometry("CATI-SWAP-USDT", "TREND_FOLLOWING", altered)

    def test_registry_contains_only_active_oos_symbols(self):
        self.assertEqual(
            {symbol for symbol, candidates in EXIT_GEOMETRY_CANDIDATES.items() if candidates},
            {"ETH-SWAP-USDT", "CATI-SWAP-USDT", "NEAR-SWAP-USDT"},
        )


if __name__ == "__main__":
    unittest.main()
