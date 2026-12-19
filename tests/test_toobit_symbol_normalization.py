import unittest

from app.main import toobit_futures_symbol


class ToobitFuturesSymbolTests(unittest.TestCase):
    def test_normalizes_spot_style_usdt_symbol(self):
        self.assertEqual(toobit_futures_symbol("BTCUSDT"), "BTC-SWAP-USDT")

    def test_normalizes_case_and_whitespace(self):
        self.assertEqual(toobit_futures_symbol("  ethusdt  "), "ETH-SWAP-USDT")

    def test_normalizes_tbv_alias(self):
        self.assertEqual(toobit_futures_symbol("TBV_BTCUSDT"), "BTC-SWAP-USDT")

    def test_preserves_canonical_contract_symbol(self):
        self.assertEqual(toobit_futures_symbol("SOL-SWAP-USDT"), "SOL-SWAP-USDT")

    def test_normalizes_tbv_canonical_contract_symbol(self):
        self.assertEqual(toobit_futures_symbol("TBV_SOL-SWAP-USDT"), "SOL-SWAP-USDT")

    def test_rejects_spot_hyphen_symbol(self):
        self.assertIsNone(toobit_futures_symbol("BTC-USDT"))

    def test_rejects_injection_and_invalid_characters(self):
        self.assertIsNone(toobit_futures_symbol("BTCUSDT&limit=100"))
        self.assertIsNone(toobit_futures_symbol("../BTCUSDT"))
        self.assertIsNone(toobit_futures_symbol(""))

    def test_rejects_non_string_values_safely(self):
        self.assertIsNone(toobit_futures_symbol(None))


if __name__ == "__main__":
    unittest.main()
