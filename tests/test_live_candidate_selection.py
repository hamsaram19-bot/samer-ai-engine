import unittest

from app.main import live_candidate_is_selected, toobit_futures_symbol
from app.live_candidate_selector import live_preflight_is_executable


class LiveCandidateSelectionTests(unittest.TestCase):
    def test_no_selected_candidate_blocks_every_live_symbol(self):
        self.assertFalse(live_candidate_is_selected("BTC-SWAP-USDT", None))
        self.assertFalse(live_candidate_is_selected("BTC-SWAP-USDC", None))

    def test_usdc_contracts_are_excluded_from_usdt_live_universe(self):
        self.assertIsNone(toobit_futures_symbol("ADA-SWAP-USDC"))
        self.assertEqual(toobit_futures_symbol("ADA-SWAP-USDT"), "ADA-SWAP-USDT")

    def test_non_usdt_contract_cannot_match_live_selection(self):
        self.assertFalse(live_candidate_is_selected("BTC-SWAP-USDC", "BTC-SWAP-USDT"))


    def test_minimum_exchange_quantity_is_not_blocked_by_application_risk_caps(self):
        self.assertTrue(live_preflight_is_executable({
            "status": "PREPARED",
            "live_order_submitted": False,
            "quantity_contracts": "0.01",
            "equity_usdt": "1000",
            "available_margin_usdt": "100",
            "configured_symbol_leverage": "20",
            "notional_usdt": "500",
            "required_margin_at_configured_leverage_usdt": "25",
        }))

    def test_only_exact_selected_usdt_contract_is_allowed(self):
        self.assertTrue(live_candidate_is_selected("BTCUSDT", "BTC-SWAP-USDT"))
        self.assertFalse(live_candidate_is_selected("ETHUSDT", "BTC-SWAP-USDT"))


if __name__ == "__main__":
    unittest.main()
