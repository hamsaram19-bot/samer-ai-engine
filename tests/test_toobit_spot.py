import unittest
from app.toobit_spot import prepare_spot_order, SpotAdapterError

INFO = {"symbols": [{
    "symbol": "BTCUSDT", "status": "TRADING",
    "filters": [
        {"filterType": "LOT_SIZE", "minQty": "0.0001", "maxQty": "10", "stepSize": "0.0001"},
        {"filterType": "PRICE_FILTER", "minPrice": "0.01", "maxPrice": "1000000", "tickSize": "0.01"},
        {"filterType": "MIN_NOTIONAL", "minNotional": "5"},
    ],
}]}

class SpotOrderValidationTests(unittest.TestCase):
    def test_limit_order_is_normalized_and_validated(self):
        result = prepare_spot_order(INFO, symbol="BTCUSDT", side="BUY", order_type="LIMIT",
                                    quantity="0.0010", price="50000.00")
        self.assertEqual(result["quantity"], "0.0010")
        self.assertEqual(result["price"], "50000.00")
        self.assertEqual(result["timeInForce"], "GTC")

    def test_market_buy_quantity_is_quote_spend(self):
        result = prepare_spot_order(INFO, symbol="BTCUSDT", side="BUY", order_type="MARKET",
                                    quantity="25")
        self.assertEqual(result["quantity"], "25")

    def test_invalid_step_is_rejected(self):
        with self.assertRaisesRegex(SpotAdapterError, "lot_size"):
            prepare_spot_order(INFO, symbol="BTCUSDT", side="SELL", order_type="LIMIT",
                               quantity="0.00011", price="50000.00")

    def test_invalid_tick_is_rejected(self):
        with self.assertRaisesRegex(SpotAdapterError, "price_filter"):
            prepare_spot_order(INFO, symbol="BTCUSDT", side="BUY", order_type="LIMIT",
                               quantity="0.0010", price="50000.001")

    def test_unknown_symbol_is_rejected(self):
        with self.assertRaises(SpotAdapterError):
            prepare_spot_order(INFO, symbol="FAKEUSDT", side="BUY", order_type="MARKET",
                               quantity="25")


    def test_limit_order_below_min_notional_is_rejected(self):
        with self.assertRaisesRegex(SpotAdapterError, "min_notional"):
            prepare_spot_order(INFO, symbol="BTCUSDT", side="BUY", order_type="LIMIT",
                               quantity="0.0001", price="10000.00")

    def test_market_buy_below_min_notional_is_rejected(self):
        with self.assertRaisesRegex(SpotAdapterError, "min_notional"):
            prepare_spot_order(INFO, symbol="BTCUSDT", side="BUY", order_type="MARKET",
                               quantity="4.99")

    def test_market_order_rejects_price(self):
        with self.assertRaisesRegex(SpotAdapterError, "must_not_include_price"):
            prepare_spot_order(INFO, symbol="BTCUSDT", side="BUY", order_type="MARKET",
                               quantity="25", price="50000")

if __name__ == "__main__":
    unittest.main()
