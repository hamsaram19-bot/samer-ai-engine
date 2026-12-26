import unittest
from unittest.mock import patch

from app.main import (
    toobit_contract_history_fetch_limit,
    toobit_contract_history_symbols,
)


class ToobitContractCandleHistoryWorkerTests(unittest.TestCase):
    def test_default_history_universe_includes_oos_candidates(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(
                toobit_contract_history_symbols(),
                [
                    "BTC-SWAP-USDT",
                    "ETH-SWAP-USDT",
                    "SOL-SWAP-USDT",
                    "CATI-SWAP-USDT",
                    "DOGE-SWAP-USDT",
                    "NEAR-SWAP-USDT",
                ],
            )

    def test_configured_symbols_are_normalized_deduplicated_and_validated(self):
        self.assertEqual(
            toobit_contract_history_symbols(
                " btc-swap-usdt, CATI-SWAP-USDT,btc-swap-usdt,not-a-contract "
            ),
            ["BTC-SWAP-USDT", "CATI-SWAP-USDT"],
        )

    def test_empty_or_invalid_config_falls_back_to_safe_default_universe(self):
        self.assertEqual(len(toobit_contract_history_symbols("")), 6)
        self.assertEqual(len(toobit_contract_history_symbols("bad")), 6)

    def test_candidate_symbols_get_one_startup_90_day_backfill_even_with_short_existing_tail(self):
        for symbol in ("CATI-SWAP-USDT", "DOGE-SWAP-USDT", "NEAR-SWAP-USDT"):
            self.assertEqual(toobit_contract_history_fetch_limit(symbol, True), 8640)

    def test_core_symbols_and_subsequent_cycles_use_bounded_rolling_refresh(self):
        self.assertEqual(toobit_contract_history_fetch_limit("BTC-SWAP-USDT", True), 1000)
        self.assertEqual(toobit_contract_history_fetch_limit("CATI-SWAP-USDT", False), 1000)
        self.assertEqual(toobit_contract_history_fetch_limit("NEAR-SWAP-USDT", False), 1000)


if __name__ == "__main__":
    unittest.main()
