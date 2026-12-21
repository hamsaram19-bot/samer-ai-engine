import unittest

from app.adaptive_market_analysis import derive_closed_candle_trend


class AdaptiveMarketAnalysisTests(unittest.TestCase):
    def candles(self, closes):
        return [{"time": i * 900000, "close": value} for i, value in enumerate(closes)]

    def test_strong_rising_closed_candles_confirm_long(self):
        closes = [100 + i * 1.5 for i in range(40)]
        result = derive_closed_candle_trend(self.candles(closes), atr=1)
        self.assertEqual(result["trend"], "LONG")
        self.assertEqual(result["closed_candle_confirmations"], 2)
        self.assertGreaterEqual(result["trend_strength"], 0.7)

    def test_strong_falling_closed_candles_confirm_short(self):
        closes = [160 - i * 1.5 for i in range(40)]
        result = derive_closed_candle_trend(self.candles(closes), atr=1)
        self.assertEqual(result["trend"], "SHORT")
        self.assertEqual(result["closed_candle_confirmations"], 2)

    def test_invalid_or_non_chronological_candles_fail_closed(self):
        candles = self.candles([100 + i for i in range(35)])
        candles[-1]["time"] = candles[-2]["time"]
        with self.assertRaises(ValueError):
            derive_closed_candle_trend(candles, atr=1)

    def test_insufficient_data_and_invalid_atr_rejected(self):
        with self.assertRaises(ValueError):
            derive_closed_candle_trend(self.candles([100] * 20), atr=1)
        with self.assertRaises(ValueError):
            derive_closed_candle_trend(self.candles([100 + i for i in range(35)]), atr=0)


if __name__ == "__main__":
    unittest.main()
