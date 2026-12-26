import unittest
from unittest.mock import patch

import app.adaptive_strategy_backtest as backtest_module
from app.short_horizon_objective import evaluate_multi_horizon_trade_objective

from app.adaptive_strategy_backtest import (
    run_regime_adaptive_backtest,
    compare_stop_geometry_out_of_sample,
    compare_exit_geometry_out_of_sample,
    compare_strategy_exit_geometry_out_of_sample,
    _shadow_candidate_eligible,
    _exit_reason_summary,
    _projected_funding_at_entry,
    _pretrade_net_reward_risk,
    compare_multi_horizon_exit_geometry_out_of_sample,
)


def rising_candles(count=220):
    return [
        {"time": i * 900000, "open": 100+i*0.4, "high": 100.5+i*0.4,
         "low": 99.8+i*0.4, "close": 100.3+i*0.4, "volume": 100}
        for i in range(count)
    ]


def stable_long_decision(_candles):
    return {
        "side": "LONG", "strategy_id": "TREND_FOLLOWING",
        "strategy_version": "test", "regime": "TRENDING",
        "setup_score": 0.9, "atr": 0.5,
    }


def strong_multi_horizon_objective(candles, *, side, entry_price, horizon_minutes, **kwargs):
    direction = 1.0 if side == "LONG" else -1.0
    return {
        "status": "MULTI_HORIZON_EDGE_PRESENT",
        "horizon_minutes": horizon_minutes,
        "atr_horizon": 0.5,
        "atr_15m": 0.5,
        "expected_move_atr": 0.75,
        "target_price": entry_price + direction * 0.375,
    }


class AdaptiveStrategyBacktestTests(unittest.TestCase):
    def test_oos_exit_reason_summary_exposes_max_hold_share(self):
        summary = _exit_reason_summary([
            {"exit_reason": "TAKE_PROFIT"},
            {"exit_reason": "STOP_LOSS"},
            {"exit_reason": "MAX_HOLD"},
            {"exit_reason": "MAX_HOLD"},
        ])
        self.assertEqual(
            summary["exit_reason_counts"],
            {"MAX_HOLD": 2, "STOP_LOSS": 1, "TAKE_PROFIT": 1},
        )
        self.assertEqual(summary["max_hold_trade_count"], 2)
        self.assertEqual(summary["max_hold_trade_pct"], 50.0)

    def test_default_oos_simulation_censors_open_positions_instead_of_time_closing(self):
        candles = rising_candles(400)
        neutral = {
            "side": "NEUTRAL", "strategy_id": "NONE", "strategy_version": "test",
            "regime": "RANGING", "setup_score": 0.0, "atr": 1.0,
        }
        long_decision = {
            "side": "LONG", "strategy_id": "TREND_FOLLOWING", "strategy_version": "test",
            "regime": "TRENDING", "setup_score": 0.9, "atr": 1.0,
        }

        split_time = candles[280]["time"]
        def select_after_oos_boundary(window):
            return long_decision if window[-1]["time"] >= split_time else neutral

        def far_target_objective(window, *, side, entry_price, horizon_minutes, **kwargs):
            return {
                "policy_version": f"samer-{horizon_minutes}m-aggregate-objective-v1",
                "status": "MULTI_HORIZON_EDGE_PRESENT",
                "side": side,
                "horizon_minutes": horizon_minutes,
                "expected_move_atr": 0.5,
                "atr_horizon": 1.0,
                "target_price": float(entry_price) + 1000.0,
            }

        with patch(
            "app.adaptive_strategy_backtest.select_regime_aware_strategy",
            side_effect=select_after_oos_boundary,
        ), patch(
            "app.adaptive_strategy_backtest.evaluate_multi_horizon_trade_objective",
            side_effect=far_target_objective,
        ):
            result = run_regime_adaptive_backtest(
                candles,
                target_horizon_minutes=60,
                minimum_oos_trades=1,
                funding_events=[{"time": 1, "rate": 0.0001, "period": "8H"}],
                funding_coverage_verified=True,
            )

        self.assertEqual(len(result["trades_detail"]), 1)
        self.assertEqual(result["trades_detail"][0]["exit_reason"], "OPEN_AT_DATA_END")
        self.assertFalse(result["trades_detail"][0]["is_closed"])
        self.assertEqual(result["validation"]["out_of_sample"]["trades"], 0)
        self.assertEqual(result["validation"]["out_of_sample"]["open_at_data_end_count"], 1)
        self.assertEqual(result["validation"]["open_at_data_end_trades"], 1)

    def test_rolling_strategy_window_matches_full_history_decisions(self):
        candles = rising_candles(400)
        for index in (59, 100, 219, 399):
            full = backtest_module.select_regime_aware_strategy(candles[:index + 1])
            bounded = backtest_module.select_regime_aware_strategy(
                backtest_module._strategy_context_window(candles, index)
            )
            self.assertEqual(bounded, full)
            self.assertLessEqual(len(backtest_module._strategy_context_window(candles, index)), 60)

    def test_bounded_objective_windows_match_full_history_for_all_horizons(self):
        candles = rising_candles(400)
        for horizon in (15, 60, 240):
            context = backtest_module._objective_context_window(candles, 399, horizon)
            full = evaluate_multi_horizon_trade_objective(
                candles, side="LONG", entry_price=candles[-1]["open"],
                horizon_minutes=horizon, strategy_id="TREND_FOLLOWING", setup_score=0.9,
            )
            bounded = evaluate_multi_horizon_trade_objective(
                context, side="LONG", entry_price=candles[-1]["open"],
                horizon_minutes=horizon, strategy_id="TREND_FOLLOWING", setup_score=0.9,
            )
            # This diagnostic intentionally describes the supplied context window;
            # all signal/target fields must remain identical to full-history evaluation.
            if "closed_horizon_bars" in full:
                self.assertLessEqual(
                    bounded["closed_horizon_bars"], full["closed_horizon_bars"]
                )
                bounded = {key: value for key, value in bounded.items() if key != "closed_horizon_bars"}
                full = {key: value for key, value in full.items() if key != "closed_horizon_bars"}
            self.assertEqual(bounded, full)

    def test_backtest_caps_strategy_and_objective_context_sizes(self):
        candles = rising_candles(400)
        strategy_lengths = []
        objective_lengths = []

        def capture_strategy(context):
            strategy_lengths.append(len(context))
            return stable_long_decision(context)

        def capture_objective(context, **kwargs):
            objective_lengths.append(len(context))
            return strong_multi_horizon_objective(context, **kwargs)

        with patch(
            "app.adaptive_strategy_backtest.select_regime_aware_strategy",
            side_effect=capture_strategy,
        ), patch(
            "app.adaptive_strategy_backtest.evaluate_multi_horizon_trade_objective",
            side_effect=capture_objective,
        ):
            run_regime_adaptive_backtest(
                candles, target_horizon_minutes=240, max_holding_candles=24,
                minimum_oos_trades=1,
            )

        self.assertTrue(strategy_lengths)
        self.assertTrue(objective_lengths)
        self.assertLessEqual(max(strategy_lengths), 60)
        self.assertLessEqual(max(objective_lengths), 336)
        self.assertGreaterEqual(max(objective_lengths), 321)

    def test_shadow_candidate_requires_live_minimum_net_reward_risk(self):
        base = {
            "net_return_pct": 1.0,
            "profit_factor": 1.2,
            "minimum_net_reward_risk_ratio": 1.99,
            "pretrade_funding_observations_complete": True,
        }
        common = {
            "funding_verified": True,
            "enough_sample": True,
            "active_folds": 5,
            "positive_folds": 4,
        }
        self.assertFalse(_shadow_candidate_eligible(base, **common))
        qualified = {**base, "minimum_net_reward_risk_ratio": 2.0}
        self.assertTrue(_shadow_candidate_eligible(qualified, **common))
        self.assertFalse(_shadow_candidate_eligible(
            qualified, **{**common, "funding_verified": False}
        ))
        self.assertFalse(_shadow_candidate_eligible(
            qualified, **{**common, "positive_folds": 2}
        ))
        self.assertFalse(_shadow_candidate_eligible(
            {**qualified, "pretrade_funding_observations_complete": False}, **common
        ))
        self.assertFalse(_shadow_candidate_eligible(
            {**qualified, "open_at_data_end_count": 1}, **common
        ))

    def test_pretrade_net_rr_rejects_target_on_wrong_side(self):
        long_wrong = _pretrade_net_reward_risk(
            side="LONG", entry=100.0, stop=99.0, target=99.5,
            fee_rate=0.0005, slippage_rate=0.001,
            funding_rate=0.0, funding_periods=0,
        )
        short_wrong = _pretrade_net_reward_risk(
            side="SHORT", entry=100.0, stop=101.0, target=100.5,
            fee_rate=0.0005, slippage_rate=0.001,
            funding_rate=0.0, funding_periods=0,
        )
        self.assertEqual(long_wrong[0], 0.0)
        self.assertLess(long_wrong[1], 0.0)
        self.assertEqual(short_wrong[0], 0.0)
        self.assertLess(short_wrong[1], 0.0)

    def test_projected_funding_uses_only_observations_known_at_entry(self):
        events = [(1_000, 0.0001, 8.0), (200_000_000, -0.0002, 8.0)]
        rate, periods, available = _projected_funding_at_entry(
            events, signal_time_ms=2_000, side="LONG",
        )
        self.assertEqual(rate, 0.0001)
        self.assertEqual(periods, 3)
        self.assertTrue(available)
        rate, periods, available = _projected_funding_at_entry(
            events, signal_time_ms=500, side="LONG",
        )
        self.assertEqual(rate, 0.0)
        self.assertEqual(periods, 3)
        self.assertFalse(available)

    def test_pretrade_gate_rejects_entries_without_fresh_funding_observation(self):
        result = run_regime_adaptive_backtest(
            rising_candles(), minimum_oos_trades=1, enforce_pretrade_net_rr=True,
        )
        diagnostics = result["strategy_signal_diagnostics"]["TREND_FOLLOWING"]
        self.assertGreater(diagnostics["funding_observation_unavailable"], 0)
        self.assertEqual(diagnostics["accepted_entries"], 0)
        self.assertEqual(result["trades_detail"], [])
        self.assertTrue(result["pretrade_net_rr_gate_enforced"])

    def test_pretrade_gate_keeps_only_entries_passing_live_net_rr(self):
        result = run_regime_adaptive_backtest(
            rising_candles(400), minimum_oos_trades=1,
            stop_atr_multiplier=0.1, target_move_multiplier=3.0,
            enforce_pretrade_net_rr=True, oos_split_fraction=0.5,
            funding_events=[{"time": 1, "rate": 0.0001, "period": "8H"}],
            funding_coverage_verified=True,
        )
        self.assertGreater(len(result["trades_detail"]), 0)
        self.assertTrue(result["pretrade_net_rr_gate_enforced"])
        self.assertTrue(all(
            trade["pretrade_net_reward_risk_ratio"] >= 2.0
            and trade["pretrade_funding_observation_available"] is True
            for trade in result["trades_detail"]
        ))
        self.assertTrue(result["validation"]["out_of_sample"]["pretrade_funding_observations_complete"])

    def test_oos_walkforward_reports_per_strategy_metrics(self):
        with patch(
            "app.adaptive_strategy_backtest.select_regime_aware_strategy",
            side_effect=stable_long_decision,
        ), patch(
            "app.adaptive_strategy_backtest.evaluate_multi_horizon_trade_objective",
            side_effect=strong_multi_horizon_objective,
        ):
            result = run_regime_adaptive_backtest(
                rising_candles(400), minimum_oos_trades=1,
                stop_atr_multiplier=0.1, target_move_multiplier=3.0,
                fee_bps_per_side=0, slippage_bps_per_side=0,
                enforce_pretrade_net_rr=True, oos_split_fraction=0.5,
                funding_events=[{"time": 1, "rate": 0.0001, "period": "8H"}],
                funding_coverage_verified=True,
            )
        strategy_rows = result["out_of_sample_strategy_metrics"]
        self.assertTrue(any(row["strategy_id"] == "TREND_FOLLOWING" for row in strategy_rows))
        folds = result["validation"]["walk_forward"]["folds"]
        self.assertTrue(all("strategy_performance" in fold for fold in folds))
        self.assertTrue(any(
            row["strategy_id"] == "TREND_FOLLOWING"
            for fold in folds for row in fold["strategy_performance"]
        ))

    def test_exit_grid_exposes_per_strategy_shadow_screen(self):
        with patch(
            "app.adaptive_strategy_backtest.select_regime_aware_strategy",
            side_effect=stable_long_decision,
        ), patch(
            "app.adaptive_strategy_backtest.evaluate_multi_horizon_trade_objective",
            side_effect=strong_multi_horizon_objective,
        ):
            result = compare_exit_geometry_out_of_sample(
                rising_candles(400), stop_atr_multipliers=(0.1,),
                target_move_multipliers=(3.0,), minimum_oos_trades=1,
                fee_bps_per_side=0, slippage_bps_per_side=0,
                funding_events=[{"time": 1, "rate": 0.0001, "period": "8H"}],
                funding_coverage_verified=True,
            )
        row = next(
            item for item in result["comparisons"]
            if item["stop_atr_multiplier"] == 0.1 and item["target_move_multiplier"] == 3.0
        )
        self.assertTrue(any(
            item["strategy_id"] == "TREND_FOLLOWING"
            for item in row["out_of_sample_strategy_metrics"]
        ))
        self.assertTrue(all(
            isinstance(item["candidate_for_shadow_only"], bool)
            for item in row["out_of_sample_strategy_metrics"]
        ))

    def test_multi_horizon_objective_uses_only_complete_utc_bars(self):
        candles = rising_candles(321)
        objective = evaluate_multi_horizon_trade_objective(
            candles, side="LONG", entry_price=candles[-1]["close"],
            horizon_minutes=240, strategy_id="TREND_FOLLOWING", setup_score=0.8,
        )
        self.assertEqual(objective["status"], "MULTI_HORIZON_EDGE_PRESENT")
        self.assertEqual(objective["horizon_minutes"], 240)
        self.assertEqual(objective["closed_horizon_bars"], 20)
        self.assertEqual(objective["source_timeframe"], "15m_aggregated_only_when_horizon_bar_fully_closed")
        self.assertGreater(objective["atr_horizon"], 0)
        self.assertGreater(objective["target_price"], candles[-1]["close"])

    def test_multi_horizon_objective_rejects_incomplete_aggregate_sample(self):
        candles = rising_candles(319)
        objective = evaluate_multi_horizon_trade_objective(
            candles, side="LONG", entry_price=candles[-1]["close"],
            horizon_minutes=240, strategy_id="TREND_FOLLOWING", setup_score=0.8,
        )
        self.assertEqual(objective["status"], "INSUFFICIENT_CLOSED_HORIZON_BARS")
        self.assertEqual(objective["closed_horizon_bars"], 19)
        self.assertIsNone(objective["target_price"])

    def test_multi_horizon_backtest_validates_horizon_and_reports_basis(self):
        result = run_regime_adaptive_backtest(
            rising_candles(400), fee_bps_per_side=5, slippage_bps_per_side=2,
            minimum_oos_trades=1, target_horizon_minutes=60, max_holding_candles=24,
        )
        self.assertEqual(result["mode"], "REGIME_ADAPTIVE_NEXT_BAR_BACKTEST")
        for trade in result["trades_detail"]:
            self.assertEqual(trade["target_horizon_minutes"], 60)
            self.assertEqual(trade["stop_atr_basis"], "TARGET_HORIZON_ATR")
        with self.assertRaises(ValueError):
            run_regime_adaptive_backtest(rising_candles(400), target_horizon_minutes=30)

    def test_next_bar_cost_aware_holdout_and_strategy_groups(self):
        result = run_regime_adaptive_backtest(
            rising_candles(), fee_bps_per_side=5, slippage_bps_per_side=2,
            minimum_oos_trades=1,
        )
        self.assertEqual(result["mode"], "REGIME_ADAPTIVE_NEXT_BAR_BACKTEST")
        self.assertEqual(result["status"], "funding_coverage_unverified")
        self.assertEqual(result["net_metrics_status"], "OBSERVED_FUNDING_ONLY_NOT_VALID_FOR_PROFITABILITY_CLAIMS")
        self.assertFalse(result["funding_coverage_verified"])
        self.assertGreater(result["validation"]["in_sample"]["trades"], 0)
        self.assertGreater(result["validation"]["out_of_sample"]["trades"], 0)
        self.assertEqual(result["validation"]["sample_status"], "REQUIRES_WALK_FORWARD_AND_SHADOW_CONFIRMATION")
        self.assertEqual(len(result["validation"]["walk_forward"]["folds"]), 5)
        self.assertIn("TREND_FOLLOWING", {x["strategy_id"] for x in result["strategy_performance"]})
        self.assertIn("TREND_FOLLOWING", {x["strategy_id"] for x in result["out_of_sample_strategy_performance"]})
        split_time = result["split_time_ms"]
        oos_groups = result["out_of_sample_strategy_performance"]
        self.assertEqual(
            sum(group["trades"] for group in oos_groups),
            result["validation"]["out_of_sample"]["trades"],
        )
        folds = result["validation"]["walk_forward"]["folds"]
        self.assertEqual(len(folds), 5)
        self.assertEqual(folds[0]["test_start_time_ms"], split_time)
        self.assertEqual(
            folds[-1]["test_end_time_ms"],
            rising_candles()[-1]["time"] + 1,
        )
        self.assertEqual(
            result["validation"]["walk_forward"]["method"],
            "five_non_overlapping_chronological_oos_windows_no_parameter_fitting",
        )
        first = result["trades_detail"][0]
        self.assertGreater(first["entry_time"], first["signal_time"])
        self.assertGreater(first["fees_pct"], 0)
        self.assertGreater(first["slippage_pct"], 0)
        self.assertLess(first["net_return_pct"], first["gross_return_pct"])
        self.assertEqual(first["target_horizon_minutes"], 15)
        self.assertFalse(first["net_return_is_fully_cost_adjusted"])
        self.assertGreaterEqual(first["target_move_atr"], 0.30)
        self.assertLessEqual(first["target_move_atr"], 0.75)
        self.assertLess(first["gross_reward_risk_ratio"], 1.0)
        self.assertLess(first["net_reward_risk_ratio"], first["gross_reward_risk_ratio"])
        self.assertIn("net_target_reward_pct", first)
        self.assertIn("mean_net_reward_risk_ratio", result["assumptions"])

    def test_stop_geometry_parameter_changes_stop_distance_without_live_promotion(self):
        candles = rising_candles()
        baseline = run_regime_adaptive_backtest(candles, minimum_oos_trades=1)
        tighter = run_regime_adaptive_backtest(
            candles, minimum_oos_trades=1, stop_atr_multiplier=0.5
        )
        self.assertEqual(baseline["stop_atr_multiplier"], 1.5)
        self.assertEqual(tighter["stop_atr_multiplier"], 0.5)
        self.assertLess(
            abs(tighter["trades_detail"][0]["entry_price"] - tighter["trades_detail"][0]["stop_price"]),
            abs(baseline["trades_detail"][0]["entry_price"] - baseline["trades_detail"][0]["stop_price"]),
        )
        self.assertFalse(tighter["assumptions"]["automatic_live_parameter_promotion"])

    def test_target_move_multiplier_changes_target_without_live_promotion(self):
        candles = rising_candles()
        baseline = run_regime_adaptive_backtest(
            candles, minimum_oos_trades=1, target_move_multiplier=1.0
        )
        wider = run_regime_adaptive_backtest(
            candles, minimum_oos_trades=1, target_move_multiplier=1.5
        )
        first_base = baseline["trades_detail"][0]
        first_wider = wider["trades_detail"][0]
        base_distance = abs(first_base["target_price"] - first_base["entry_reference_price"])
        wider_distance = abs(first_wider["target_price"] - first_wider["entry_reference_price"])
        self.assertAlmostEqual(wider_distance / base_distance, 1.5, places=5)
        self.assertEqual(wider["target_move_multiplier"], 1.5)
        self.assertFalse(wider["assumptions"]["automatic_live_parameter_promotion"])
        extended = run_regime_adaptive_backtest(candles, minimum_oos_trades=1, target_move_multiplier=6.0)
        self.assertEqual(extended["target_move_multiplier"], 6.0)
        self.assertFalse(extended["assumptions"]["automatic_live_parameter_promotion"])

    def test_joint_exit_geometry_grid_keeps_live_policies_unchanged(self):
        result = compare_exit_geometry_out_of_sample(
            rising_candles(),
            stop_atr_multipliers=(0.5, 1.0),
            target_move_multipliers=(0.75, 1.25),
            minimum_oos_trades=1,
            funding_coverage_verified=False,
        )
        self.assertEqual(result["mode"], "JOINT_STOP_TARGET_GEOMETRY_OUT_OF_SAMPLE_COMPARISON")
        self.assertTrue(result["same_data_and_costs_for_all_candidates"])
        self.assertFalse(result["live_execution_changed"])
        self.assertFalse(result["live_stop_policy_changed"])
        self.assertFalse(result["live_target_policy_changed"])
        self.assertEqual(len(result["comparisons"]), 9)
        self.assertTrue(all(not row["candidate_for_shadow_only"] for row in result["comparisons"]))

    def test_joint_exit_geometry_reuses_signal_calculations_across_grid(self):
        candles = rising_candles()
        original = backtest_module.select_regime_aware_strategy
        with patch(
            "app.adaptive_strategy_backtest.select_regime_aware_strategy",
            wraps=original,
        ) as strategy_selector:
            compare_exit_geometry_out_of_sample(
                candles,
                stop_atr_multipliers=(0.5, 1.0),
                target_move_multipliers=(0.75, 1.25),
                minimum_oos_trades=1,
            )
        # The same signal index is evaluated once across all 9 geometry pairs.
        self.assertLessEqual(strategy_selector.call_count, len(candles) - 60)

    def test_joint_exit_geometry_rejects_invalid_target_grid(self):
        with self.assertRaisesRegex(ValueError, "invalid_exit_geometry_target_grid"):
            compare_exit_geometry_out_of_sample(
                rising_candles(), target_move_multipliers=(float("nan"),)
            )

    def test_joint_exit_geometry_accepts_wider_research_only_target_grid(self):
        result = compare_exit_geometry_out_of_sample(
            rising_candles(),
            stop_atr_multipliers=(2.5, 3.0),
            target_move_multipliers=(2.5, 3.0, 4.0, 6.0),
            minimum_oos_trades=1,
            funding_coverage_verified=False,
        )
        self.assertIn(2.5, result["stop_multipliers_tested"])
        self.assertIn(3.0, result["stop_multipliers_tested"])
        self.assertIn(2.5, result["target_move_multipliers_tested"])
        self.assertIn(3.0, result["target_move_multipliers_tested"])
        self.assertIn(4.0, result["target_move_multipliers_tested"])
        self.assertIn(6.0, result["target_move_multipliers_tested"])
        self.assertFalse(result["live_execution_changed"])
        self.assertFalse(result["live_stop_policy_changed"])
        self.assertFalse(result["live_target_policy_changed"])

    def test_strategy_exit_geometry_isolated_and_never_promoted_without_funding(self):
        result = compare_strategy_exit_geometry_out_of_sample(
            rising_candles(),
            stop_atr_multipliers=(0.5,),
            target_move_multipliers=(0.75,),
            minimum_oos_trades=1,
            funding_coverage_verified=False,
        )
        self.assertEqual(result["mode"], "PER_STRATEGY_JOINT_STOP_TARGET_GEOMETRY_OUT_OF_SAMPLE")
        self.assertEqual(set(result["strategy_results"]), {"TREND_FOLLOWING", "MOMENTUM", "MEAN_REVERSION", "BREAKOUT"})
        for strategy_id, isolated in result["strategy_results"].items():
            self.assertEqual(isolated["strategy_id_filter"], strategy_id)
            self.assertEqual(isolated["mode"], "STRATEGY_FILTERED_JOINT_STOP_TARGET_GEOMETRY")
            self.assertTrue(all(not row["candidate_for_shadow_only"] for row in isolated["comparisons"]))
            self.assertFalse(isolated["live_execution_changed"])

    def test_strategy_signal_diagnostics_distinguish_breakout_edges_from_rejections(self):
        decision = {
            "side": "LONG", "strategy_id": "BREAKOUT", "strategy_version": "test",
            "regime": "TRANSITIONAL", "setup_score": 0.9, "atr": 0.5,
        }
        with patch(
            "app.adaptive_strategy_backtest.select_regime_aware_strategy",
            return_value=decision,
        ), patch(
            "app.adaptive_strategy_backtest.evaluate_multi_horizon_trade_objective",
            side_effect=lambda candles, side, entry_price, **kwargs: {
                "status": "WEAK_15M_DIRECTIONAL_EDGE",
                "expected_move_atr": 0.0,
                "target_price": None,
            },
        ):
            result = run_regime_adaptive_backtest(
                rising_candles(), strategy_id_filter="BREAKOUT", minimum_oos_trades=1,
            )
        diagnostics = result["strategy_signal_diagnostics"]["BREAKOUT"]
        self.assertGreater(diagnostics["directional_signals"], 0)
        self.assertEqual(diagnostics["weak_edge"], diagnostics["directional_signals"])
        self.assertEqual(diagnostics["edge_present"], 0)
        self.assertEqual(diagnostics["accepted_entries"], 0)
        self.assertEqual(result["validation"]["out_of_sample"]["trades"], 0)

    def test_filtered_strategy_diagnostics_include_zero_count_when_model_has_no_signals(self):
        decision = {
            "side": "LONG", "strategy_id": "TREND_FOLLOWING", "strategy_version": "test",
            "regime": "TRENDING", "setup_score": 0.8, "atr": 0.5,
        }
        with patch(
            "app.adaptive_strategy_backtest.select_regime_aware_strategy",
            return_value=decision,
        ):
            result = run_regime_adaptive_backtest(
                rising_candles(), strategy_id_filter="BREAKOUT", minimum_oos_trades=1,
            )
        self.assertEqual(
            result["strategy_signal_diagnostics"],
            {"BREAKOUT": {
                "directional_signals": 0, "edge_present": 0, "weak_edge": 0,
                "objective_unavailable": 0, "accepted_entries": 0,
                "net_economics_rejected": 0, "net_rr_below_minimum": 0,
                "funding_observation_unavailable": 0,
                "bars_evaluated": len(rising_candles()) - 60,
                "transitional_regime_bars": 0, "high_volatility_regime_bars": 0,
                "range_break_up_bars": 0, "range_break_down_bars": 0,
                "volume_confirmed_bars": 0, "breakout_condition_bars": 0,
                "range_break_directional_bars": 0,
                "volume_ratio_ge_1_0": 0, "volume_ratio_ge_1_1": 0,
                "volume_ratio_ge_1_25": 0, "volume_ratio_ge_1_5": 0,
                "volume_ratio_max": 0.0,
            }},
        )
        self.assertEqual(result["validation"]["out_of_sample"]["trades"], 0)

    def test_strategy_filter_rejects_unknown_model(self):
        with self.assertRaisesRegex(ValueError, "invalid_strategy_id_filter"):
            run_regime_adaptive_backtest(
                rising_candles(), strategy_id_filter="UNKNOWN"
            )

    def test_stop_geometry_grid_keeps_live_policy_unchanged_and_requires_full_funding(self):
        result = compare_stop_geometry_out_of_sample(
            rising_candles(), stop_atr_multipliers=(0.5, 1.0), minimum_oos_trades=1,
            funding_coverage_verified=False,
        )
        self.assertEqual(result["mode"], "STOP_GEOMETRY_OUT_OF_SAMPLE_COMPARISON")
        self.assertTrue(result["same_data_and_costs_for_all_candidates"])
        self.assertFalse(result["live_execution_changed"])
        self.assertFalse(result["live_stop_policy_changed"])
        self.assertEqual(
            [row["stop_atr_multiplier"] for row in result["comparisons"]],
            [0.5, 1.0, 1.5],
        )
        self.assertTrue(all(not row["candidate_for_shadow_only"] for row in result["comparisons"]))

    def test_rejects_invalid_stop_geometry_grid(self):
        with self.assertRaisesRegex(ValueError, "invalid_stop_geometry_grid"):
            compare_stop_geometry_out_of_sample(rising_candles(), stop_atr_multipliers=(0.05,))

    def test_funding_settlements_are_applied_with_side_sign(self):
        candles = rising_candles()
        baseline = run_regime_adaptive_backtest(candles, minimum_oos_trades=1)
        held_trade = next(
            trade for trade in baseline["trades_detail"]
            if trade["exit_time"] > trade["entry_time"] and trade["side"] == "LONG"
        )
        event_time = held_trade["exit_time"]
        result = run_regime_adaptive_backtest(
            candles, funding_events=[{"time": event_time, "rate": 0.001}],
            minimum_oos_trades=1,
        )
        matched = next(
            trade for trade in result["trades_detail"]
            if trade["entry_time"] == held_trade["entry_time"]
        )
        self.assertEqual(matched["funding_events"], 1)
        self.assertLess(matched["funding_pnl_pct"], 0)

    def test_rejects_non_15m_or_gapped_candles(self):
        candles = rising_candles()
        candles[80]["time"] += 900000
        with self.assertRaisesRegex(ValueError, "backtest_requires_contiguous_15m_candles"):
            run_regime_adaptive_backtest(candles)
        candles = rising_candles()
        for row in candles:
            row["time"] = row["time"] // 3
        with self.assertRaisesRegex(ValueError, "backtest_requires_aligned_15m_candles"):
            run_regime_adaptive_backtest(candles)

    def test_invalid_inputs_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "insufficient_backtest_candles"):
            run_regime_adaptive_backtest(rising_candles(50))
        with self.assertRaisesRegex(ValueError, "invalid_fee_bps_per_side"):
            run_regime_adaptive_backtest(rising_candles(), fee_bps_per_side=float("nan"))


if __name__ == "__main__":
    unittest.main()
