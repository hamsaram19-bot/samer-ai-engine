import unittest
from decimal import Decimal

from app.live_candidate_selector import (
    candidate_quality_score,
    live_preflight_is_executable,
    rank_live_candidates,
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
            "available_margin_usdt": "500", "configured_symbol_leverage": "3",
            "daily_pnl_usdt": "0", "risk_amount_usdt": "5",
            "existing_open_risk_usdt": "2", "notional_usdt": "100",
            "required_margin_at_3x_usdt": "33.33",
            "risk_limits": {
                "per_trade_pct": "0.5", "portfolio_open_risk_pct": "1.5",
                "daily_loss_pct": "2", "max_leverage": "3",
                "max_single_notional_pct": "10",
            },
        }

    def test_quality_ranking_prefers_more_independent_confirmations(self):
        weaker = self._candidate("AAA-SWAP-USDT", 1)
        stronger = self._candidate("BBB-SWAP-USDT", 1, "CONFIRMS", "POSITION_BUILDUP_CONFIRMS")
        ranked = rank_live_candidates([weaker, stronger])
        self.assertEqual(ranked[0]["signal"]["symbol"], "BBB-SWAP-USDT")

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

    def test_preflight_rejects_any_risk_cap_breach(self):
        data = self._preflight()
        data["risk_amount_usdt"] = "5.01"
        self.assertFalse(live_preflight_is_executable(data))
        data = self._preflight()
        data["notional_usdt"] = "100.01"
        self.assertFalse(live_preflight_is_executable(data))
        data = self._preflight()
        data["existing_open_risk_usdt"] = "11"
        self.assertFalse(live_preflight_is_executable(data))
        data = self._preflight()
        data["daily_pnl_usdt"] = "-20"
        self.assertFalse(live_preflight_is_executable(data))
        data = self._preflight()
        data["required_margin_at_3x_usdt"] = "500.01"
        self.assertFalse(live_preflight_is_executable(data))

    def test_invalid_or_missing_preflight_data_fails_closed(self):
        self.assertFalse(live_preflight_is_executable({}))
        data = self._preflight()
        data["equity_usdt"] = "NaN"
        self.assertFalse(live_preflight_is_executable(data))


if __name__ == "__main__":
    unittest.main()
