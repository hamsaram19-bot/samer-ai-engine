import math
import unittest

from app.multi_agent_research import evaluate_multi_agent_research


NOW = 1_800_000_000_000


def candles(interval, slope=1.0, count=40):
    base = NOW - count * interval
    rows = []
    for i in range(count):
        close = 100 + slope * i + 1.5 * math.sin(i * math.pi / 2 + math.pi / 4)
        rows.append({
            "time": base + i * interval,
            "open": close - 0.2 * slope,
            "high": close + 0.5,
            "low": close - 0.5,
            "close": close,
            "volume": 100 + (20 if i == count - 1 else 0),
        })
    return rows


def snapshot(slope=1.0):
    return {
        "symbol": "BTC-SWAP-USDT",
        "generated_at_ms": NOW - 1000,
        "market": {
            "candles": {
                "5m": candles(300_000, slope),
                "15m": candles(900_000, slope),
                "1h": candles(3_600_000, slope),
            },
            "funding_rate": 0.0001,
            "spread_bps": 2.0,
            "orderbook_imbalance": 0.4 if slope > 0 else -0.4,
            "open_interest_change_pct": 3.0,
        },
        "account": {
            "equity_usdt": 1000,
            "available_margin_usdt": 500,
            "open_risk_usdt": 5,
            "max_open_risk_pct": 0.05,
            "per_trade_risk_pct": 0.01,
        },
    }


class MultiAgentResearchTests(unittest.TestCase):
    def test_aligned_evidence_returns_advisory_long(self):
        result = evaluate_multi_agent_research(snapshot(), now_ms=NOW)
        self.assertEqual(result["decision"], "LONG", result)
        self.assertEqual(result["decision_reason"], "independent_evidence_aligned")
        self.assertEqual(len(result["agents"]), 4)
        self.assertEqual(result["execution_authority"], "NONE")
        self.assertFalse(result["live_order_submitted"])
        self.assertFalse(result["score_is_win_probability"])

    def test_aligned_downtrend_returns_advisory_short(self):
        result = evaluate_multi_agent_research(snapshot(-1.0), now_ms=NOW)
        self.assertEqual(result["decision"], "SHORT", result)

    def test_market_disagreement_forces_no_trade(self):
        data = snapshot()
        data["market"]["orderbook_imbalance"] = -0.8
        result = evaluate_multi_agent_research(data, now_ms=NOW)
        self.assertEqual(result["decision"], "NO_TRADE")
        self.assertEqual(result["decision_reason"], "agent_disagreement_or_insufficient_confirmation")
        self.assertIn("market:direction_disagrees", result["countercase"])

    def test_extreme_funding_conflict_forces_no_trade(self):
        data = snapshot()
        data["market"]["funding_rate"] = 0.004
        result = evaluate_multi_agent_research(data, now_ms=NOW)
        self.assertEqual(result["decision"], "NO_TRADE")
        self.assertIn("market:extreme_funding", result["conflicts"])
        self.assertIn("market:extreme_funding", result["countercase"])

    def test_contracting_open_interest_is_preserved_in_countercase(self):
        data = snapshot()
        data["market"]["open_interest_change_pct"] = -3.0
        result = evaluate_multi_agent_research(data, now_ms=NOW)
        self.assertEqual(result["decision"], "LONG")
        self.assertIn("market:open_interest_contracting", result["countercase"])

    def test_missing_risk_data_is_advisory_and_does_not_veto_direction(self):
        data = snapshot()
        del data["account"]["available_margin_usdt"]
        result = evaluate_multi_agent_research(data, now_ms=NOW)
        self.assertEqual(result["decision"], "LONG")
        self.assertEqual(result["blockers"], [])
        self.assertTrue(any("risk:" in item for item in result["risk_advisories"]))
        self.assertEqual(result["risk_recommendation"]["role"], "ADVISORY_ONLY")
        self.assertEqual(result["risk_recommendation"]["position_size_authority"], "NONE")

    def test_risk_agent_returns_atr_levels_and_cost_excluded_notional_estimate(self):
        result = evaluate_multi_agent_research(snapshot(), now_ms=NOW)
        metrics = {item["metric"]: item["value"] for item in result["risk_recommendation"]["evidence"]}
        self.assertGreater(metrics["suggested_stop_distance"], 0)
        self.assertAlmostEqual(metrics["suggested_take_profit_distance"], metrics["suggested_stop_distance"] * 2)
        self.assertGreater(metrics["suggested_notional_usdt_before_costs"], 0)
        self.assertFalse(result["risk_recommendation"]["costs_included"])
        self.assertEqual(result["risk_recommendation"]["position_size_authority"], "NONE")
        self.assertGreater(result["risk_recommendation"]["suggested_stop_distance"], 0)
        self.assertGreater(result["risk_recommendation"]["suggested_take_profit_distance"], 0)
        self.assertGreater(result["risk_recommendation"]["suggested_notional_usdt_before_costs"], 0)

    def test_risk_recommendation_exposes_directional_advisory_prices_and_cost_gaps(self):
        long_result = evaluate_multi_agent_research(snapshot(), now_ms=NOW)
        long_risk = long_result["risk_recommendation"]
        self.assertEqual(long_risk["price_levels_status"], "ADVISORY_ONLY")
        self.assertLess(long_risk["suggested_stop_loss_price"], long_risk["reference_entry_price"])
        self.assertGreater(long_risk["suggested_take_profit_price"], long_risk["reference_entry_price"])
        self.assertEqual(long_risk["cost_estimates_status"],
                         "NOT_AVAILABLE_NO_VERIFIED_FEE_FUNDING_SLIPPAGE_INPUTS")
        self.assertIsNone(long_risk["estimated_fees_usdt"])
        self.assertIsNone(long_risk["estimated_funding_usdt"])
        self.assertIsNone(long_risk["estimated_slippage_usdt"])

        short_result = evaluate_multi_agent_research(snapshot(-1.0), now_ms=NOW)
        short_risk = short_result["risk_recommendation"]
        self.assertGreater(short_risk["suggested_stop_loss_price"], short_risk["reference_entry_price"])
        self.assertLess(short_risk["suggested_take_profit_price"], short_risk["reference_entry_price"])

        no_trade_data = snapshot()
        no_trade_data["market"]["orderbook_imbalance"] = -0.8
        no_trade = evaluate_multi_agent_research(no_trade_data, now_ms=NOW)
        self.assertEqual(no_trade["decision"], "NO_TRADE")
        self.assertIsNone(no_trade["risk_recommendation"]["suggested_stop_loss_price"])
        self.assertIsNone(no_trade["risk_recommendation"]["suggested_take_profit_price"])

    def test_stale_snapshot_rejected(self):
        data = snapshot()
        data["generated_at_ms"] = NOW - 60_001
        with self.assertRaises(ValueError):
            evaluate_multi_agent_research(data, now_ms=NOW)

    def test_stale_candles_block_decision(self):
        data = snapshot()
        for row in data["market"]["candles"]["15m"]:
            row["time"] -= 3 * 900_000
        result = evaluate_multi_agent_research(data, now_ms=NOW)
        self.assertEqual(result["decision"], "NO_TRADE")
        self.assertIn("technical:stale_candles", result["blockers"])

    def test_wide_spread_blocks_decision(self):
        data = snapshot()
        data["market"]["spread_bps"] = 20
        result = evaluate_multi_agent_research(data, now_ms=NOW)
        self.assertEqual(result["decision"], "NO_TRADE")
        self.assertIn("market:spread_exceeds_limit", result["blockers"])

    def test_risk_budget_over_headroom_is_advisory_not_directional_veto(self):
        data = snapshot()
        data["account"]["open_risk_usdt"] = 49
        result = evaluate_multi_agent_research(data, now_ms=NOW)
        self.assertEqual(result["decision"], "LONG")
        self.assertIn("risk:per_trade_budget_capped_by_portfolio_headroom", result["risk_advisories"])
        self.assertNotIn("risk:per_trade_budget_capped_by_portfolio_headroom", result["blockers"])
        self.assertEqual(result["risk_recommendation"]["status"], "WARNING")

    def test_forming_candle_fails_closed(self):
        data = snapshot()
        result = evaluate_multi_agent_research(data, now_ms=NOW - 1)
        self.assertEqual(result["decision"], "NO_TRADE")
        self.assertIn("trend:forming_candle", result["blockers"])

    def test_invalid_nonfinite_inputs_do_not_leak_into_decision(self):
        data = snapshot()
        data["market"]["funding_rate"] = float("nan")
        result = evaluate_multi_agent_research(data, now_ms=NOW)
        self.assertEqual(result["decision"], "NO_TRADE")
        self.assertIn("market:invalid_funding_rate", result["blockers"])

    def test_countercase_and_agent_evidence_are_recorded(self):
        result = evaluate_multi_agent_research(snapshot(), now_ms=NOW)
        self.assertTrue(all("evidence" in item and "concerns" in item for item in result["agents"]))
        self.assertIsInstance(result["countercase"], list)


if __name__ == "__main__":
    unittest.main()
