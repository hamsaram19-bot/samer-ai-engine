import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import adaptive_entry_exit_shadow as shadow
from app import adaptive_entry_exit_shadow_worker as shadow_worker


def candles(count=82):
    rows = []
    start = 1_800_000_000_000
    for i in range(count):
        rows.append({
            "time": start + i * shadow.INTERVAL_MS,
            "open": 100.0, "high": 100.5, "low": 99.5,
            "close": 100.0, "volume": 100.0,
        })
    return rows


def decision_for(history):
    if len(history) == 60:
        return {"side": "LONG", "strategy_id": "TREND_FOLLOWING", "setup_score": 0.8, "atr": 1.0}
    return {"side": "NEUTRAL", "strategy_id": "NONE", "setup_score": 0.0, "atr": 1.0}


class AdaptiveEntryExitShadowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp.name) / "shadow.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def test_default_geometry_stays_open_until_stop_or_target_without_time_exit(self):
        bars = candles(100)
        for bar in bars:
            bar.update({"high": 100.1, "low": 99.9, "open": 100.0, "close": 100.0})
        decision = {
            "side": "LONG", "strategy_id": "TREND_FOLLOWING",
            "setup_score": 0.9, "atr": 1.0,
        }
        objective = {
            "status": "MULTI_HORIZON_EDGE_PRESENT",
            "side": "LONG", "horizon_minutes": 60,
            "atr_horizon": 1.0, "expected_move_atr": 0.5,
            "target_price": 101.0,
        }
        with patch.object(shadow, "select_regime_aware_strategy", return_value=decision), \
             patch.object(shadow, "evaluate_multi_horizon_trade_objective", return_value=objective):
            open_result = shadow._simulate(
                bars, 60, stop_atr=0.5, target_multiplier=4.0,
                fee_bps_per_side=5.0, slippage_bps_per_side=10.0,
                funding_events=[], max_holding_candles=None,
                target_horizon_minutes=60,
            )
            capped_result = shadow._simulate(
                bars, 60, stop_atr=0.5, target_multiplier=4.0,
                fee_bps_per_side=5.0, slippage_bps_per_side=10.0,
                funding_events=[], max_holding_candles=24,
                target_horizon_minutes=60,
            )
        self.assertEqual(open_result["status"], "OPEN")
        self.assertIsNone(open_result.get("exit_time_ms"))
        self.assertEqual(capped_result["status"], "CLOSED")
        self.assertEqual(capped_result["exit_reason"], "MAX_HOLD")

    def test_enters_on_next_bar_open_and_deduplicates_replay(self):
        bars = candles()
        bars[60].update({"open": 101.0, "high": 101.2, "low": 100.8, "close": 101.0})
        bars[61].update({"open": 101.0, "high": 103.0, "low": 100.8, "close": 102.5})
        with patch.object(shadow, "select_regime_aware_strategy", side_effect=decision_for), \
             patch.object(shadow, "evaluate_15m_trade_objective", return_value={"status": "15M_EDGE_PRESENT", "target_price": 102.0}):
            first = shadow.process_closed_candles(
                "BTC-SWAP-USDT", bars, candidates=({"stop_atr": 1.0, "target_multiplier": 1.0},),
                db_path=self.db_path,
            )
            second = shadow.process_closed_candles(
                "BTC-SWAP-USDT", bars, candidates=({"stop_atr": 1.0, "target_multiplier": 1.0},),
                db_path=self.db_path,
            )
        self.assertEqual(first["signals_created"], 1)
        self.assertEqual(second["signals_created"], 0)
        rows = shadow.list_shadow_trades("BTC-SWAP-USDT", simulation_version=2, db_path=self.db_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["entry_time_ms"], bars[60]["time"])
        self.assertEqual(rows[0]["entry_price"], 101.0)
        self.assertEqual(rows[0]["status"], "CLOSED")
        self.assertEqual(rows[0]["exit_reason"], "TAKE_PROFIT")
        self.assertFalse(__import__("json").loads(rows[0]["metadata_json"])["live_order_submission"])
        summary = shadow.summarize_shadow_trades("BTC-SWAP-USDT", simulation_version=2, db_path=self.db_path)
        self.assertEqual(summary["total_records"], 1)
        self.assertEqual(summary["closed_hypothetical_trades"], 1)
        self.assertEqual(summary["winning_hypothetical_trades"], 1)
        self.assertGreater(summary["average_winning_trade_net_pct"], 0)
        self.assertIsNone(summary["profit_factor"])
        self.assertEqual(summary["strategy_breakdown"][0]["strategy_id"], "TREND_FOLLOWING")
        self.assertEqual(summary["exit_reason_breakdown"][0]["exit_reason"], "TAKE_PROFIT")
        self.assertEqual(summary["exchange_mutations"], 0)

    def test_stop_wins_when_stop_and_target_hit_same_candle(self):
        bars = candles()
        bars[60].update({"open": 100.0, "high": 103.0, "low": 98.0, "close": 100.0})
        with patch.object(shadow, "select_regime_aware_strategy", side_effect=decision_for), \
             patch.object(shadow, "evaluate_15m_trade_objective", return_value={"status": "15M_EDGE_PRESENT", "target_price": 102.0}):
            shadow.process_closed_candles(
                "BTC-SWAP-USDT", bars, candidates=({"stop_atr": 1.0, "target_multiplier": 1.0},),
                db_path=self.db_path,
            )
        row = shadow.list_shadow_trades("BTC-SWAP-USDT", simulation_version=2, db_path=self.db_path)[0]
        self.assertEqual(row["exit_reason"], "STOP_LOSS")

    def test_does_not_open_overlapping_positions_for_same_geometry(self):
        bars = candles()

        def repeated_signals(history):
            if 60 <= len(history) <= 70:
                return {"side": "LONG", "strategy_id": "TREND_FOLLOWING", "setup_score": 0.8, "atr": 1.0}
            return {"side": "NEUTRAL", "strategy_id": "NONE", "setup_score": 0.0, "atr": 1.0}

        with patch.object(shadow, "select_regime_aware_strategy", side_effect=repeated_signals), \
             patch.object(shadow, "evaluate_15m_trade_objective", return_value={"status": "15M_EDGE_PRESENT", "target_price": 120.0}):
            result = shadow.process_closed_candles(
                "BTC-SWAP-USDT", bars, candidates=({"stop_atr": 1.0, "target_multiplier": 1.0},),
                max_holding_candles=20, db_path=self.db_path,
            )
        rows = shadow.list_shadow_trades("BTC-SWAP-USDT", simulation_version=2, db_path=self.db_path)
        self.assertEqual(result["signals_created"], 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["simulation_version"], 2)
        self.assertEqual(rows[0]["status"], "CLOSED")
        self.assertEqual(rows[0]["candles_held"], 21)

    def test_forward_shadow_baselines_without_backfill_then_records_only_new_signals(self):
        bars = candles()
        with patch.object(shadow, "select_regime_aware_strategy", return_value={
            "side": "LONG", "strategy_id": "TREND_FOLLOWING", "setup_score": 0.8, "atr": 1.0,
        }):
            baseline = shadow.process_forward_closed_candles(
                "SOL-SWAP-USDT", bars,
                candidates=({"strategy_id": "TREND_FOLLOWING", "stop_atr": 0.1, "target_multiplier": 3.0, "target_horizon_minutes": 15, "max_holding_candles": 20},),
                db_path=self.db_path,
            )
        self.assertTrue(baseline["initialized"])
        self.assertEqual(baseline["signals_created"], 0)
        self.assertEqual(shadow.list_shadow_trades("SOL-SWAP-USDT", db_path=self.db_path), [])

        bars.extend(candles(84)[82:])
        bars[83].update({"open": 100.0, "high": 110.0, "low": 99.5, "close": 108.0})
        def only_latest_new_bar(history):
            if len(history) == 83:
                return {"side": "LONG", "strategy_id": "TREND_FOLLOWING", "setup_score": 0.8, "atr": 1.0}
            return {"side": "NEUTRAL", "strategy_id": "NONE", "setup_score": 0.0, "atr": 1.0}
        with patch.object(shadow, "select_regime_aware_strategy", side_effect=only_latest_new_bar), \
             patch.object(shadow, "evaluate_15m_trade_objective", return_value={"status": "15M_EDGE_PRESENT", "target_price": 102.0}):
            first = shadow.process_forward_closed_candles(
                "SOL-SWAP-USDT", bars,
                candidates=({"strategy_id": "TREND_FOLLOWING", "stop_atr": 0.1, "target_multiplier": 3.0, "target_horizon_minutes": 15, "max_holding_candles": 20},),
                funding_events=[{"time": 1, "rate": 0.0001, "period": "8H"}],
                fee_bps_per_side=5.0,
                slippage_bps_per_side=2.0,
                funding_coverage_verified=True,
                db_path=self.db_path,
            )
            replay = shadow.process_forward_closed_candles(
                "SOL-SWAP-USDT", bars,
                candidates=({"strategy_id": "TREND_FOLLOWING", "stop_atr": 0.1, "target_multiplier": 3.0, "target_horizon_minutes": 15, "max_holding_candles": 20},),
                funding_events=[{"time": 1, "rate": 0.0001, "period": "8H"}],
                funding_coverage_verified=True,
                db_path=self.db_path,
            )
        rows = shadow.list_shadow_trades("SOL-SWAP-USDT", db_path=self.db_path)
        self.assertEqual(first["signals_created"], 1)
        self.assertEqual(replay["signals_created"], 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["simulation_version"], 3)
        self.assertEqual(rows[0]["status"], "CLOSED")
        self.assertEqual(shadow.summarize_shadow_trades("SOL-SWAP-USDT", db_path=self.db_path)["closed_hypothetical_trades"], 1)

    def test_forward_shadow_does_not_apply_sol_geometry_to_other_strategies(self):
        bars = candles()
        shadow.process_forward_closed_candles("SOL-SWAP-USDT", bars, db_path=self.db_path)
        bars.extend(candles(84)[82:])
        with patch.object(shadow, "select_regime_aware_strategy", return_value={
            "side": "LONG", "strategy_id": "MOMENTUM", "setup_score": 0.8, "atr": 1.0,
        }):
            result = shadow.process_forward_closed_candles(
                "SOL-SWAP-USDT", bars, funding_coverage_verified=True, db_path=self.db_path,
            )
        self.assertEqual(result["signals_created"], 0)
        self.assertEqual(shadow.list_shadow_trades("SOL-SWAP-USDT", db_path=self.db_path), [])

    def test_eth_is_supported_by_read_only_shadow_api_symbol_allowlist(self):
        self.assertEqual(
            shadow.SUPPORTED_ENTRY_SHADOW_SYMBOLS,
            frozenset({"BTC-SWAP-USDT", "ETH-SWAP-USDT", "SOL-SWAP-USDT", "DOGE-SWAP-USDT", "CATI-SWAP-USDT", "ADA-SWAP-USDT", "GWEI-SWAP-USDT", "NEAR-SWAP-USDT"}),
        )
        self.assertEqual(
            shadow.ACTIVE_ENTRY_SHADOW_SYMBOLS,
            frozenset({"CATI-SWAP-USDT", "ETH-SWAP-USDT", "NEAR-SWAP-USDT"}),
        )
        self.assertEqual(shadow.DEFAULT_CANDIDATES["BTC-SWAP-USDT"], ())
        self.assertEqual(shadow.DEFAULT_CANDIDATES["SOL-SWAP-USDT"], ())
        self.assertEqual(shadow.DEFAULT_CANDIDATES["GWEI-SWAP-USDT"], ())
        self.assertEqual(shadow.DEFAULT_CANDIDATES["DOGE-SWAP-USDT"], ())
        self.assertEqual(shadow.DEFAULT_CANDIDATES["ADA-SWAP-USDT"], ())
        self.assertEqual(shadow.DEFAULT_CANDIDATES["CATI-SWAP-USDT"], ({
            "strategy_id": "TREND_FOLLOWING",
            "stop_atr": 0.5,
            "target_multiplier": 4.0,
            "target_horizon_minutes": 15,
            "max_holding_candles": None,
        },))
        self.assertEqual(shadow.DEFAULT_CANDIDATES["ETH-SWAP-USDT"], ({
            "strategy_id": "TREND_FOLLOWING",
            "stop_atr": 0.5,
            "target_multiplier": 3.5,
            "target_horizon_minutes": 60,
            "max_holding_candles": None,
        },))
        self.assertEqual(shadow.DEFAULT_CANDIDATES["NEAR-SWAP-USDT"], ({
            "strategy_id": "TREND_FOLLOWING",
            "stop_atr": 1.0,
            "target_multiplier": 6.0,
            "target_horizon_minutes": 15,
            "max_holding_candles": None,
        },))

    def test_oos_candidates_run_forward_only_with_verified_funding(self):
        for symbol in ("CATI-SWAP-USDT", "ETH-SWAP-USDT", "NEAR-SWAP-USDT"):
            with self.subTest(symbol=symbol):
                expected = shadow.DEFAULT_CANDIDATES[symbol][0]
                bars = candles(100)
                baseline = shadow.process_forward_closed_candles(
                    symbol, bars, db_path=self.db_path,
                )
                self.assertTrue(baseline["initialized"])
                self.assertEqual(baseline["signals_created"], 0)
                bars.extend(candles(102)[100:])
                bars[101].update({"open": 100.0, "high": 104.0, "low": 99.8, "close": 103.5})
                decision = {
                    "side": "LONG", "strategy_id": "TREND_FOLLOWING",
                    "setup_score": 0.9, "atr": 0.5,
                }
                objective_15m = {
                    "status": "15M_EDGE_PRESENT", "side": "LONG",
                    "horizon_minutes": 15, "expected_move_atr": 0.5,
                    "atr_15m": 0.5, "target_price": 100.25,
                }
                objective_60m = {
                    "status": "MULTI_HORIZON_EDGE_PRESENT", "side": "LONG",
                    "horizon_minutes": 60, "expected_move_atr": 0.5,
                    "atr_horizon": 0.5, "target_price": 100.25,
                }
                simulated = {
                    "status": "OPEN", "strategy_id": "TREND_FOLLOWING", "side": "LONG",
                    "entry_time_ms": bars[101]["time"], "entry_price": 100.0,
                    "stop_price": 99.5, "target_price": 104.0,
                    "gross_return_pct": 0.0, "fees_pct": 0.1,
                    "slippage_pct": 0.2, "funding_return_pct": 0.0,
                    "net_return_pct": 0.1, "max_favorable_excursion_pct": 0.0,
                    "max_adverse_excursion_pct": 0.0, "candles_held": 0,
                    "pretrade_economics": {"net_reward_risk_ratio": 2.2},
                }
                with patch.object(shadow, "select_regime_aware_strategy", return_value=decision), \
                     patch.object(shadow, "evaluate_15m_trade_objective", return_value=objective_15m), \
                     patch.object(shadow, "evaluate_multi_horizon_trade_objective", return_value=objective_60m), \
                     patch.object(shadow, "_simulate", return_value=simulated) as simulate:
                    result = shadow.process_forward_closed_candles(
                        symbol, bars,
                        funding_events=[{"time": 1, "rate": 0.0001, "period": "8H"}],
                        fee_bps_per_side=5.0,
                        slippage_bps_per_side=10.0,
                        funding_coverage_verified=True,
                        db_path=self.db_path,
                    )
                self.assertEqual(simulate.call_args.kwargs["stop_atr"], expected["stop_atr"])
                self.assertEqual(simulate.call_args.kwargs["target_multiplier"], expected["target_multiplier"])
                self.assertEqual(simulate.call_args.kwargs["target_horizon_minutes"], expected["target_horizon_minutes"])
                self.assertIsNone(simulate.call_args.kwargs["max_holding_candles"])
                self.assertTrue(simulate.call_args.kwargs["enforce_pretrade_net_rr"])
                rows = shadow.list_shadow_trades(symbol, db_path=self.db_path)
                self.assertEqual(result["signals_created"], 1)
                self.assertEqual(len(rows), 1)
                metadata = __import__("json").loads(rows[0]["metadata_json"])
                self.assertTrue(metadata["funding_coverage_verified"])
                self.assertGreaterEqual(
                    metadata["pretrade_economics"]["net_reward_risk_ratio"], 2.0,
                )
                self.assertFalse(metadata["live_order_submission"])
                self.assertEqual(metadata["simulation_policy"], "FORWARD_ONLY_AFTER_ACTIVATION_V3")

    def test_near_breakout_candidate_runs_forward_only_with_live_costs_and_verified_funding(self):
        symbol = "NEAR-SWAP-USDT"
        bars = candles(100)
        baseline = shadow.process_forward_closed_candles(
            symbol, bars, db_path=self.db_path,
        )
        self.assertTrue(baseline["initialized"])
        bars.extend(candles(102)[100:])
        bars[101].update({"open": 100.0, "high": 104.0, "low": 99.8, "close": 103.5})
        decision = {
            "side": "LONG", "strategy_id": "BREAKOUT",
            "setup_score": 0.9, "atr": 0.5,
        }
        simulated = {
            "status": "OPEN", "strategy_id": "BREAKOUT", "side": "LONG",
            "entry_time_ms": bars[101]["time"], "entry_price": 100.0,
            "stop_price": 99.5, "target_price": 104.0,
            "gross_return_pct": 0.0, "fees_pct": 0.1,
            "slippage_pct": 0.2, "funding_return_pct": 0.0,
            "net_return_pct": 0.1, "max_favorable_excursion_pct": 0.0,
            "max_adverse_excursion_pct": 0.0, "candles_held": 0,
            "pretrade_economics": {"net_reward_risk_ratio": 2.03341},
        }
        with patch.object(shadow, "select_regime_aware_strategy", return_value=decision), \
             patch.object(shadow, "evaluate_multi_horizon_trade_objective", return_value={
                 "status": "MULTI_HORIZON_EDGE_PRESENT", "target_price": 101.0,
                 "atr_horizon": 1.0,
             }), patch.object(shadow, "_simulate", return_value=simulated) as simulate:
            result = shadow.process_forward_closed_candles(
                symbol, bars,
                funding_events=[{"time": 1, "rate": 0.0001, "period": "8H"}],
                fee_bps_per_side=5.0,
                slippage_bps_per_side=10.0,
                funding_coverage_verified=True,
                db_path=self.db_path,
            )
        rows = shadow.list_shadow_trades(symbol, db_path=self.db_path)
        self.assertEqual(result["signals_created"], 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["strategy_id"], "BREAKOUT")
        simulate.assert_called_once()
        self.assertEqual(simulate.call_args.kwargs["stop_atr"], 0.5)
        self.assertEqual(simulate.call_args.kwargs["target_multiplier"], 4.0)
        self.assertEqual(simulate.call_args.kwargs["target_horizon_minutes"], 60)
        self.assertIsNone(simulate.call_args.kwargs["max_holding_candles"])
        self.assertEqual(simulate.call_args.kwargs["slippage_bps_per_side"], 10.0)
        self.assertTrue(simulate.call_args.kwargs["enforce_pretrade_net_rr"])
        metadata = __import__("json").loads(rows[0]["metadata_json"])
        self.assertEqual(metadata["target_horizon_minutes"], 60)
        self.assertIsNone(metadata["max_holding_candles"])
        self.assertTrue(metadata["funding_coverage_verified"])
        self.assertEqual(metadata["cost_assumptions"]["slippage_bps_per_side"], 10.0)
        self.assertGreaterEqual(metadata["pretrade_economics"]["net_reward_risk_ratio"], 2.0)
        self.assertFalse(metadata["live_order_submission"])
        self.assertEqual(metadata["simulation_policy"], "FORWARD_ONLY_AFTER_ACTIVATION_V3")

    def test_sol_forward_candidate_uses_1h_objective_and_live_pretrade_gate(self):
        bars = candles(100)
        baseline = shadow.process_forward_closed_candles(
            "SOL-SWAP-USDT", bars, db_path=self.db_path,
        )
        self.assertTrue(baseline["initialized"])
        bars.extend(candles(102)[100:])
        bars[101].update({"open": 100.0, "high": 104.0, "low": 99.8, "close": 103.5})
        with patch.object(shadow, "select_regime_aware_strategy", return_value={
            "side": "LONG", "strategy_id": "TREND_FOLLOWING", "setup_score": 0.9, "atr": 0.5,
        }), patch.object(shadow, "evaluate_multi_horizon_trade_objective", return_value={
            "status": "MULTI_HORIZON_EDGE_PRESENT", "target_price": 101.0, "atr_horizon": 1.0,
        }) as objective:
            result = shadow.process_forward_closed_candles(
                "SOL-SWAP-USDT", bars,
                candidates=({"strategy_id": "TREND_FOLLOWING", "stop_atr": 0.5, "target_multiplier": 3.0, "target_horizon_minutes": 60, "max_holding_candles": 24},),
                funding_events=[{"time": 1, "rate": 0.0001, "period": "8H"}],
                funding_coverage_verified=True,
                db_path=self.db_path,
            )
        rows = shadow.list_shadow_trades("SOL-SWAP-USDT", db_path=self.db_path)
        self.assertEqual(result["signals_created"], 1)
        objective.assert_called_once()
        self.assertEqual(objective.call_args.kwargs["horizon_minutes"], 60)
        self.assertEqual(rows[0]["status"], "CLOSED")
        self.assertEqual(rows[0]["target_price"], 103.0)
        metadata = __import__("json").loads(rows[0]["metadata_json"])
        self.assertEqual(metadata["target_horizon_minutes"], 60)
        self.assertEqual(metadata["max_holding_candles"], 24)
        self.assertGreaterEqual(metadata["pretrade_economics"]["net_reward_risk_ratio"], 2.0)
        self.assertFalse(metadata["live_order_submission"])

    def test_six_x_target_is_supported_in_batch_and_forward_shadow(self):
        candidate = {
            "strategy_id": "TREND_FOLLOWING",
            "stop_atr": 0.5,
            "target_multiplier": 6.0,
            "target_horizon_minutes": 60,
            "max_holding_candles": 24,
        }
        bars = candles(82)
        with patch.object(shadow, "select_regime_aware_strategy", side_effect=decision_for), \
             patch.object(shadow, "evaluate_multi_horizon_trade_objective", return_value={
                 "status": "MULTI_HORIZON_EDGE_PRESENT", "target_price": 101.0, "atr_horizon": 1.0,
             }):
            batch = shadow.process_closed_candles(
                "SOL-SWAP-USDT", bars, candidates=(candidate,), db_path=self.db_path,
            )
        batch_rows = shadow.list_shadow_trades("SOL-SWAP-USDT", simulation_version=2, db_path=self.db_path)
        self.assertEqual(batch["signals_created"], 1)
        self.assertEqual(batch_rows[0]["target_price"], 106.0)

        forward_db = str(Path(self.temp.name) / "forward-shadow.sqlite3")
        forward_bars = candles(100)
        baseline = shadow.process_forward_closed_candles(
            "SOL-SWAP-USDT", forward_bars, candidates=(candidate,), db_path=forward_db,
        )
        self.assertTrue(baseline["initialized"])
        forward_bars.extend(candles(102)[100:])
        forward_bars[101].update({"open": 100.0, "high": 110.0, "low": 99.8, "close": 108.0})
        with patch.object(shadow, "select_regime_aware_strategy", return_value={
            "side": "LONG", "strategy_id": "TREND_FOLLOWING", "setup_score": 0.9, "atr": 0.5,
        }), patch.object(shadow, "evaluate_multi_horizon_trade_objective", return_value={
            "status": "MULTI_HORIZON_EDGE_PRESENT", "target_price": 101.0, "atr_horizon": 1.0,
        }):
            forward = shadow.process_forward_closed_candles(
                "SOL-SWAP-USDT", forward_bars, candidates=(candidate,),
                funding_events=[{"time": 1, "rate": 0.0001, "period": "8H"}],
                funding_coverage_verified=True, db_path=forward_db,
            )
        forward_rows = shadow.list_shadow_trades("SOL-SWAP-USDT", db_path=forward_db)
        self.assertEqual(forward["signals_created"], 1)
        self.assertEqual(forward_rows[0]["target_price"], 106.0)
        self.assertEqual(forward_rows[0]["exit_reason"], "TAKE_PROFIT")
        metadata = __import__("json").loads(forward_rows[0]["metadata_json"])
        self.assertGreaterEqual(metadata["pretrade_economics"]["net_reward_risk_ratio"], 2.0)
        self.assertFalse(metadata["live_order_submission"])

    def test_simulator_rejects_long_target_below_entry(self):
        bars = candles(82)
        with patch.object(shadow, "select_regime_aware_strategy", return_value={
            "side": "LONG", "strategy_id": "TREND_FOLLOWING", "setup_score": 0.9, "atr": 0.5,
        }), patch.object(shadow, "evaluate_15m_trade_objective", return_value={
            "status": "15M_EDGE_PRESENT", "target_price": 99.0,
        }):
            result = shadow._simulate(
                bars, 60, stop_atr=0.5, target_multiplier=1.0,
                fee_bps_per_side=5.0, slippage_bps_per_side=10.0,
                funding_events=[], max_holding_candles=20,
            )
        self.assertEqual(result["status"], "REJECTED")
        self.assertEqual(result["reason"], "INVALID_PROTECTIVE_GEOMETRY")

    def test_open_shadow_refresh_preserves_original_pretrade_economics(self):
        bars = candles(100)
        shadow.process_forward_closed_candles("SOL-SWAP-USDT", bars, db_path=self.db_path)
        bars.extend(candles(102)[100:])
        bars[101].update({"open": 100.0, "high": 100.5, "low": 99.8, "close": 100.2})
        decision = {
            "side": "LONG", "strategy_id": "TREND_FOLLOWING", "setup_score": 0.9, "atr": 0.5,
        }
        objective = {
            "status": "MULTI_HORIZON_EDGE_PRESENT", "target_price": 101.0, "atr_horizon": 1.0,
        }
        funding = [{"time": 1, "rate": 0.0001, "period": "8H"}]
        with patch.object(shadow, "select_regime_aware_strategy", return_value=decision), \
             patch.object(shadow, "evaluate_multi_horizon_trade_objective", return_value=objective):
            first = shadow.process_forward_closed_candles(
                "SOL-SWAP-USDT", bars,
                candidates=({"strategy_id": "TREND_FOLLOWING", "stop_atr": 0.5, "target_multiplier": 3.0, "target_horizon_minutes": 60, "max_holding_candles": 24},),
                funding_events=funding, funding_coverage_verified=True, db_path=self.db_path,
            )
            # No default entry candidate is eligible, but the open row must still be refreshed.
            second = shadow.process_forward_closed_candles(
                "SOL-SWAP-USDT", bars, funding_events=funding,
                funding_coverage_verified=True, db_path=self.db_path,
            )
        self.assertEqual(first["signals_created"], 1)
        self.assertEqual(second["open_or_updated"], 1)
        rows = shadow.list_shadow_trades("SOL-SWAP-USDT", db_path=self.db_path)
        metadata = __import__("json").loads(rows[0]["metadata_json"])
        self.assertIsNotNone(metadata["pretrade_economics"])
        self.assertGreaterEqual(metadata["pretrade_economics"]["net_reward_risk_ratio"], 2.0)
        self.assertTrue(metadata["funding_coverage_verified"])

    def test_worker_keeps_existing_symbols_and_schedules_all_active_candidates(self):
        with patch.dict("os.environ", {
            "SAMER_TOOBIT_ENTRY_EXIT_SHADOW_SYMBOLS": "BTC-SWAP-USDT,ETH-SWAP-USDT,SOL-SWAP-USDT"
        }):
            self.assertEqual(
                shadow_worker.entry_exit_shadow_symbols(),
                ["BTC-SWAP-USDT", "ETH-SWAP-USDT", "SOL-SWAP-USDT", "CATI-SWAP-USDT", "DOGE-SWAP-USDT", "NEAR-SWAP-USDT"],
            )
        self.assertEqual(
            shadow.ACTIVE_ENTRY_SHADOW_SYMBOLS,
            frozenset({"DOGE-SWAP-USDT", "CATI-SWAP-USDT", "NEAR-SWAP-USDT"}),
        )

    def test_forward_shadow_waits_for_verified_funding_without_advancing_cursor(self):
        symbol = "DOGE-SWAP-USDT"
        bars = candles(100)
        shadow.process_forward_closed_candles(symbol, bars, db_path=self.db_path)
        bars.extend(candles(102)[100:])
        decision = {
            "side": "LONG", "strategy_id": "TREND_FOLLOWING", "setup_score": 0.9, "atr": 0.5,
        }
        simulated = {
            "status": "OPEN", "strategy_id": "TREND_FOLLOWING", "side": "LONG",
            "entry_time_ms": bars[101]["time"], "entry_price": 100.0,
            "stop_price": 99.5, "target_price": 103.0,
            "gross_return_pct": 0.0, "fees_pct": 0.1,
            "slippage_pct": 0.2, "funding_return_pct": 0.0,
            "net_return_pct": 0.1, "max_favorable_excursion_pct": 0.0,
            "max_adverse_excursion_pct": 0.0, "candles_held": 0,
            "pretrade_economics": {"net_reward_risk_ratio": 2.01309},
        }
        with patch.object(shadow, "select_regime_aware_strategy", return_value=decision), \
             patch.object(shadow, "_simulate", return_value=simulated) as simulate:
            unverified = shadow.process_forward_closed_candles(
                symbol, bars,
                funding_events=[{"time": 1, "rate": 0.0001, "period": "8H"}],
                fee_bps_per_side=5.0, slippage_bps_per_side=10.0,
                funding_coverage_verified=False, db_path=self.db_path,
            )
            self.assertEqual(unverified["signals_created"], 0)
            simulate.assert_not_called()
            verified = shadow.process_forward_closed_candles(
                symbol, bars,
                funding_events=[{"time": 1, "rate": 0.0001, "period": "8H"}],
                fee_bps_per_side=5.0, slippage_bps_per_side=10.0,
                funding_coverage_verified=True, db_path=self.db_path,
            )
        self.assertEqual(verified["signals_created"], 1)
        simulate.assert_called_once()
        rows = shadow.list_shadow_trades(symbol, db_path=self.db_path)
        self.assertEqual(len(rows), 1)
        metadata = __import__("json").loads(rows[0]["metadata_json"])
        self.assertTrue(metadata["funding_coverage_verified"])
        self.assertGreaterEqual(metadata["pretrade_economics"]["net_reward_risk_ratio"], 2.0)
        self.assertFalse(metadata["live_order_submission"])

    def test_no_default_forward_entries_for_symbol_without_oos_eligible_geometry(self):
        bars = candles(100)
        shadow.process_forward_closed_candles("BTC-SWAP-USDT", bars, db_path=self.db_path)
        bars.extend(candles(102)[100:])
        with patch.object(shadow, "select_regime_aware_strategy", return_value={
            "side": "LONG", "strategy_id": "TREND_FOLLOWING", "setup_score": 0.9, "atr": 0.5,
        }):
            result = shadow.process_forward_closed_candles(
                "BTC-SWAP-USDT", bars, funding_coverage_verified=True, db_path=self.db_path,
            )
        self.assertEqual(result["signals_created"], 0)
        self.assertEqual(shadow.list_shadow_trades("BTC-SWAP-USDT", db_path=self.db_path), [])
        self.assertEqual(
            shadow.ACTIVE_ENTRY_SHADOW_SYMBOLS,
            frozenset({"DOGE-SWAP-USDT", "CATI-SWAP-USDT", "NEAR-SWAP-USDT"}),
        )

    def test_ada_and_sol_have_no_default_forward_entries_after_oos_qualification_expires(self):
        for symbol in ("ADA-SWAP-USDT", "SOL-SWAP-USDT"):
            with self.subTest(symbol=symbol):
                bars = candles(100)
                shadow.process_forward_closed_candles(symbol, bars, db_path=self.db_path)
                bars.extend(candles(102)[100:])
                with patch.object(shadow, "select_regime_aware_strategy", return_value={
                    "side": "LONG", "strategy_id": "TREND_FOLLOWING", "setup_score": 0.9, "atr": 0.5,
                }):
                    result = shadow.process_forward_closed_candles(
                        symbol, bars, funding_coverage_verified=True, db_path=self.db_path,
                    )
                self.assertEqual(result["signals_created"], 0)
                self.assertEqual(shadow.list_shadow_trades(symbol, db_path=self.db_path), [])
                self.assertEqual(shadow.DEFAULT_CANDIDATES[symbol], ())
                self.assertIn(symbol, shadow.SUPPORTED_ENTRY_SHADOW_SYMBOLS)

    def test_rejects_symbols_without_oos_candidate(self):
        with self.assertRaisesRegex(ValueError, "symbol_has_no_oos_shadow_candidate"):
            shadow.process_closed_candles("BNB-SWAP-USDT", candles(), db_path=self.db_path)

    def test_rejects_gapped_candle_history(self):
        bars = candles()
        bars[10]["time"] += shadow.INTERVAL_MS
        with self.assertRaisesRegex(ValueError, "non_contiguous_shadow_candles"):
            shadow.process_closed_candles("BTC-SWAP-USDT", bars, db_path=self.db_path)


if __name__ == "__main__":
    unittest.main()
