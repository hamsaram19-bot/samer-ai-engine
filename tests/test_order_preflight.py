import unittest

from app.order_preflight import validate_futures_order_intent


class FuturesOrderPreflightTests(unittest.TestCase):
    def test_valid_market_intent_is_validation_only(self):
        result = validate_futures_order_intent("BTC-SWAP-USDT", "buy", "market", "0.01")
        self.assertTrue(result["validated"])
        self.assertFalse(result["execution_allowed"])
        self.assertFalse(result["live_order_submitted"])
        self.assertEqual(result["quantity"], "0.01")
        self.assertIsNone(result["price"])

    def test_valid_limit_intent_normalizes_fields(self):
        result = validate_futures_order_intent(" eth-swap-usdt ", "sell", "limit", "2.5", "3200.00")
        self.assertEqual(result["symbol"], "ETH-SWAP-USDT")
        self.assertEqual(result["side"], "SELL")
        self.assertEqual(result["type"], "LIMIT")
        self.assertEqual(result["price"], "3200.00")
        self.assertFalse(result["execution_allowed"])

    def test_rejects_noncanonical_symbols(self):
        for symbol in ("BTCUSDT", "BTC-USDT", "BTC-SWAP-USDC", "../BTC-SWAP-USDT", ""):
            with self.subTest(symbol=symbol), self.assertRaises(ValueError):
                validate_futures_order_intent(symbol, "BUY", "MARKET", "1")

    def test_rejects_invalid_sides(self):
        for side in ("", "HOLD", "BUY/SELL", "SHORT"):
            with self.subTest(side=side), self.assertRaises(ValueError):
                validate_futures_order_intent("BTC-SWAP-USDT", side, "MARKET", "1")

    def test_rejects_unsupported_order_types(self):
        for order_type in ("", "STOP", "STOP_MARKET", "UNKNOWN"):
            with self.subTest(order_type=order_type), self.assertRaises(ValueError):
                validate_futures_order_intent("BTC-SWAP-USDT", "BUY", order_type, "1")

    def test_rejects_invalid_quantities(self):
        for quantity in (None, 0, -1, "NaN", "Infinity", "abc", True):
            with self.subTest(quantity=quantity), self.assertRaises(ValueError):
                validate_futures_order_intent("BTC-SWAP-USDT", "BUY", "MARKET", quantity)

    def test_limit_requires_positive_finite_price(self):
        for price in (None, 0, -1, "NaN", "Infinity", "bad"):
            with self.subTest(price=price), self.assertRaises(ValueError):
                validate_futures_order_intent("BTC-SWAP-USDT", "BUY", "LIMIT", "1", price)

    def test_market_rejects_price(self):
        with self.assertRaises(ValueError):
            validate_futures_order_intent("BTC-SWAP-USDT", "BUY", "MARKET", "1", "100")

    def test_no_input_can_enable_execution(self):
        for order_type, price in (("MARKET", None), ("LIMIT", "100")):
            result = validate_futures_order_intent("BTC-SWAP-USDT", "BUY", order_type, "0.1", price)
            self.assertFalse(result["execution_allowed"])
            self.assertFalse(result["live_order_submitted"])


if __name__ == "__main__":
    unittest.main()
