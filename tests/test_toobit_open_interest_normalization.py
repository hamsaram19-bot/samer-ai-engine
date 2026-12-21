import unittest

from app.main import parse_open_interest_value


class ToobitOpenInterestNormalizationTests(unittest.TestCase):
    def test_documented_size_field(self):
        payload = {"openInterestList": [{"symbol": "BTC-SWAP-USDT", "size": "12.5"}]}
        self.assertEqual(parse_open_interest_value(payload, "BTC-SWAP-USDT"), 12.5)

    def test_open_interest_alias_and_symbol_id(self):
        payload = {"data": {"symbolId": "BTC-SWAP-USDT", "openInterest": "21.75"}}
        self.assertEqual(parse_open_interest_value(payload, "BTC-SWAP-USDT"), 21.75)

    def test_rejects_duplicate_symbol_matches(self):
        payload = {"openInterestList": [
            {"symbol": "BTC-SWAP-USDT", "size": "12.5"},
            {"symbol": "BTC-SWAP-USDT", "openInterest": "13.5"},
        ]}
        self.assertIsNone(parse_open_interest_value(payload, "BTC-SWAP-USDT"))

    def test_rejects_non_positive_or_non_finite_values(self):
        for value in ("0", "-1", "nan", "inf", "not-a-number"):
            with self.subTest(value=value):
                payload = {"symbol": "BTC-SWAP-USDT", "size": value}
                self.assertIsNone(parse_open_interest_value(payload, "BTC-SWAP-USDT"))

    def test_does_not_match_another_symbol(self):
        payload = {"symbol": "ETH-SWAP-USDT", "openInterest": "21.75"}
        self.assertIsNone(parse_open_interest_value(payload, "BTC-SWAP-USDT"))


if __name__ == "__main__":
    unittest.main()
