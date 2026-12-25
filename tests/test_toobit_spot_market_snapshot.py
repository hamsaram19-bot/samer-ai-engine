import unittest

from app.toobit_spot import normalize_spot_market_snapshot, SpotAdapterError


class SpotMarketSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.now = 10_000_000_000
        self.klines = []
        for i in range(61):
            opened = self.now - (61 - i) * 900_000
            self.klines.append([opened, "100", "102", "99", "101", "10"])
        self.depth = {
            "t": self.now - 1000,
            "b": [["100", "2"], ["99.9", "1"]],
            "a": [["100.1", "1"], ["100.2", "1"]],
        }
        self.trades = [
            {"p": "100", "q": "0.2", "t": self.now - 500, "ibm": False},
            {"p": "100", "q": "0.1", "t": self.now - 400, "ibm": True},
        ]

    def normalize(self, **overrides):
        args = dict(symbol="BTCUSDT", server_time={"serverTime": str(self.now)},
                    klines=self.klines, depth=self.depth, trades=self.trades,
                    now_ms=self.now)
        args.update(overrides)
        return normalize_spot_market_snapshot(**args)

    def test_builds_fresh_closed_candles_and_microstructure(self):
        result = self.normalize()
        self.assertEqual(result["closed_candle_count"], 61)
        self.assertEqual(result["candles_interval"], "15m")
        self.assertAlmostEqual(result["trade_flow_imbalance"], 1 / 3)
        self.assertGreater(result["orderbook_imbalance"], 0)
        self.assertGreater(float(result["spread_bps"]), 0)
        self.assertFalse(result["exchange_order_submitted"])

    def test_stale_depth_fails_closed(self):
        depth = {**self.depth, "t": self.now - 31_000}
        with self.assertRaisesRegex(SpotAdapterError, "stale_spot_orderbook"):
            self.normalize(depth=depth)

    def test_unclosed_last_candle_is_not_used(self):
        klines = list(self.klines)
        klines[-1] = [self.now - 100, "100", "102", "99", "101", "10"]
        result = self.normalize(klines=klines)
        self.assertEqual(result["closed_candle_count"], 60)
        self.assertEqual(result["candles"][-1]["time"], self.now - 2 * 900_000)

    def test_server_clock_skew_fails_closed(self):
        with self.assertRaisesRegex(SpotAdapterError, "server_time_skew"):
            self.normalize(now_ms=self.now + 31_000)

    def test_stale_trade_flow_fails_closed(self):
        trades = [{**self.trades[0], "t": self.now - 61_000}]
        with self.assertRaisesRegex(SpotAdapterError, "stale_spot_trade_flow"):
            self.normalize(trades=trades)

    def test_short_symbol_rejected(self):
        with self.assertRaisesRegex(SpotAdapterError, "invalid_spot_symbol"):
            self.normalize(symbol="BTC")


if __name__ == "__main__":
    unittest.main()
