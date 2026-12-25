import unittest
from decimal import Decimal

from app.live_candidate_selector import (
    candidate_quality_score,
    live_preflight_is_executable,
    rank_live_candidates,
    exclude_candidates_with_open_positions,
    candidate_symbol_is_selected,
)


class LiveCandidateSelectorTests(unittest.TestCase):
    def _candidate(self, symbol, score, flow="NO_DATA", oi="NEUTRAL", book=0.2):
        return {
            "signal": {"symbol": symbol, "side": "LONG", "entry_price": "100", "atr": "2"},
            "gate": {
                "eligible": True, "score": score,
                "trade_flow_signal": flow, "oi_signal": oi, "news_blocked": False,
            },
            "market_context": {"orderbook_imbalance": book},
        }

    def _preflight(self):
        return {
            "status": "PREPARED", "live_order_submitted": False,
            "quantity_contracts": "2", "equity_usdt": "1000",
            "available_margin_usdt": "500", "configured_symbol_leverage": "5",
            "notional_usdt": "100",
            "required_margin_at_configured_leverage_usdt": "20",
        }

    def test_open_same_side_position_is_filtered_but_opposite_side_is_kept(self):
        candidates = [
            self._candidate("AAA-SWAP-USDT", 3),
            self._candidate("BBB-SWAP-USDT", 2),
        ]
        candidates[1]["signal"]["side"] = "SHORT"
        positions = [
            {"symbol": "AAAUSDT", "side": "LONG", "contracts": "2"},
            {"symbol": "BBB-SWAP-USDT", "side": "LONG", "contracts": "1"},
        ]
        filtered = exclude_candidates_with_open_positions(candidates, positions)
        self.assertEqual([x["signal"]["symbol"] for x in filtered], ["BBB-SWAP-USDT"])

    def test_zero_contract_position_does_not_block_candidate(self):
        candidate = self._candidate("AAA-SWAP-USDT", 3)
        filtered = exclude_candidates_with_open_positions(
            [candidate],
            [{"symbol": "AAA-SWAP-USDT", "side": "LONG", "contracts": "0"}],
        )
        self.assertEqual(filtered, [candidate])

    def test_selected_symbols_allow_multiple_preflight_approved_entries(self):
        selected = {"AAA-SWAP-USDT", "BBB-SWAP-USDT"}
        self.assertTrue(candidate_symbol_is_selected("AAAUSDT", selected))
        self.assertTrue(candidate_symbol_is_selected("TBV_BBBUSDT", selected))
        self.assertFalse(candidate_symbol_is_selected("CCCUSDT", selected))
        self.assertFalse(candidate_symbol_is_selected("AAAUSDT", set()))
        self.assertTrue(candidate_symbol_is_selected("BTCUSDT", "BTC-SWAP-USDT"))

    def test_quality_ranking_prefers_more_independent_confirmations(self):
        weaker = self._candidate("AAA-SWAP-USDT", 1)
        stronger = self._candidate("BBB-SWAP-USDT", 1, "CONFIRMS", "POSITION_BUILDUP_CONFIRMS")
        ranked = rank_live_candidates([weaker, stronger])
        self.assertEqual(ranked[0]["signal"]["symbol"], "BBB-SWAP-USDT")


    def test_quality_ranking_uses_directional_flow_depth_and_15m_oi(self):
        weak = self._candidate("AAA-SWAP-USDT", 1, "NEUTRAL", "NEUTRAL", book=0.13)
        strong = self._candidate("BBB-SWAP-USDT", 1, "CONFIRMS", "POSITION_BUILDUP_CONFIRMS", book=0.35)
        strong["gate"]["oi_15m_signal"] = "15M_BUILDUP_CONFIRMS"
        strong["market_context"].update({
            "trade_flow_imbalance": "0.42",
            "trade_flow_age_ms": 900,
            "funding_rate": "-0.0001",
            "long_account": "0.52",
        })
        ranked = rank_live_candidates([weak, strong])
        self.assertEqual(ranked[0]["signal"]["symbol"], "BBB-SWAP-USDT")

    def test_15m_oi_opposition_penalizes_candidate(self):
        confirmed = self._candidate("AAA-SWAP-USDT", 1, "NEUTRAL", "NEUTRAL", book=0.13)
        opposed = self._candidate("BBB-SWAP-USDT", 1, "NEUTRAL", "NEUTRAL", book=0.13)
        opposed["gate"]["oi_15m_signal"] = "15M_BUILDUP_OPPOSES"
        confirmed["gate"]["oi_15m_signal"] = "15M_BUILDUP_CONFIRMS"
        self.assertGreater(candidate_quality_score(confirmed), candidate_quality_score(opposed))

    def test_quality_ranking_uses_validated_15m_objective_strength(self):
        ordinary = self._candidate("AAA-SWAP-USDT", 1)
        strong_15m = self._candidate("BBB-SWAP-USDT", 1)
        strong_15m["signal"]["trade_objective"] = {
            "status": "15M_EDGE_PRESENT", "side": "LONG",
            "horizon_minutes": 15, "directional_score": 0.9,
            "expected_move_atr": 0.7,
        }
        ranked = rank_live_candidates([ordinary, strong_15m])
        self.assertEqual(ranked[0]["signal"]["symbol"], "BBB-SWAP-USDT")

    def test_quality_score_penalizes_stale_flow_and_directional_crowding(self):
        balanced = self._candidate("AAA-SWAP-USDT", 1, "CONFIRMS", "NEUTRAL", book=0.2)
        stale_crowded = self._candidate("BBB-SWAP-USDT", 1, "CONFIRMS", "NEUTRAL", book=0.2)
        stale_crowded["market_context"].update({
            "trade_flow_imbalance": "0.2",
            "trade_flow_age_ms": 30000,
            "long_account": "0.95",
        })
        self.assertGreater(candidate_quality_score(balanced), candidate_quality_score(stale_crowded))

    def test_ties_are_stable_by_symbol(self):
        ranked = rank_live_candidates([
            self._candidate("ZZZ-SWAP-USDT", 2),
            self._candidate("AAA-SWAP-USDT", 2),
        ])
        self.assertEqual([x["signal"]["symbol"] for x in ranked], ["AAA-SWAP-USDT", "ZZZ-SWAP-USDT"])

    def test_rejects_non_eligible_or_news_blocked_candidates(self):
        candidate = self._candidate("AAA-SWAP-USDT", 3)
        candidate["gate"]["eligible"] = False
        self.assertEqual(rank_live_candidates([candidate]), [])
        candidate["gate"]["eligible"] = True
        candidate["gate"]["news_blocked"] = True
        self.assertEqual(rank_live_candidates([candidate]), [])

    def test_preflight_must_be_prepared_and_not_submitted(self):
        self.assertTrue(live_preflight_is_executable(self._preflight()))
        data = self._preflight()
        data["status"] = "BLOCKED"
        self.assertFalse(live_preflight_is_executable(data))
        data = self._preflight()
        data["live_order_submitted"] = True
        self.assertFalse(live_preflight_is_executable(data))

    def test_preflight_ignores_removed_application_caps_but_checks_exchange_margin(self):
        data = self._preflight()
        data["daily_pnl_usdt"] = "-200"
        data["risk_amount_usdt"] = "999"
        data["existing_open_risk_usdt"] = "999"
        data["risk_limits"] = {"max_leverage": "3", "daily_loss_pct": "2"}
        self.assertTrue(live_preflight_is_executable(data))
        data["required_margin_at_configured_leverage_usdt"] = "500.01"
        self.assertFalse(live_preflight_is_executable(data))

    def test_invalid_or_missing_preflight_data_fails_closed(self):
        self.assertFalse(live_preflight_is_executable({}))
        data = self._preflight()
        data["equity_usdt"] = "NaN"
        self.assertFalse(live_preflight_is_executable(data))


if __name__ == "__main__":
    unittest.main()
