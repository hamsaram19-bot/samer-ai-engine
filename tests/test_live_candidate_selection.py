import unittest

from app.main import live_candidate_is_selected


class LiveCandidateSelectionTests(unittest.TestCase):
    def test_no_selected_candidate_blocks_every_live_symbol(self):
        self.assertFalse(live_candidate_is_selected("BTC-SWAP-USDT", None))
        self.assertFalse(live_candidate_is_selected("BTC-SWAP-USDC", None))

    def test_non_usdt_contract_cannot_match_live_selection(self):
        self.assertFalse(live_candidate_is_selected("BTC-SWAP-USDC", "BTC-SWAP-USDT"))

    def test_only_exact_selected_usdt_contract_is_allowed(self):
        self.assertTrue(live_candidate_is_selected("BTCUSDT", "BTC-SWAP-USDT"))
        self.assertFalse(live_candidate_is_selected("ETHUSDT", "BTC-SWAP-USDT"))


if __name__ == "__main__":
    unittest.main()
