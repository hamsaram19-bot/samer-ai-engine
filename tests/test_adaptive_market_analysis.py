import unittest

from app.adaptive_market_analysis import derive_closed_candle_trend, validate_closed_candle_sequence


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


    def test_closed_candle_sequence_accepts_fresh_contiguous_bars(self):
        candles = self.candles([100 + i for i in range(35)])
        result = validate_closed_candle_sequence(
            candles, interval_ms=900000, now_ms=35 * 900000 + 1000
        )
        self.assertTrue(result["valid"])
        self.assertEqual(result["candle_count"], 35)

    def test_closed_candle_sequence_rejects_gap_and_stale_data(self):
        candles = self.candles([100 + i for i in range(35)])
        candles[-1]["time"] += 900000
        with self.assertRaises(ValueError):
            validate_closed_candle_sequence(
                candles, interval_ms=900000, now_ms=36 * 900000 + 1000
            )
        candles = self.candles([100 + i for i in range(35)])
        with self.assertRaises(ValueError):
            validate_closed_candle_sequence(
                candles, interval_ms=900000, now_ms=40 * 900000
            )

    def test_closed_candle_sequence_rejects_forming_or_misaligned_bar(self):
        candles = self.candles([100 + i for i in range(35)])
        with self.assertRaises(ValueError):
            validate_closed_candle_sequence(
                candles, interval_ms=900000, now_ms=34 * 900000 + 1
            )
        candles[3]["time"] += 1
        with self.assertRaises(ValueError):
            validate_closed_candle_sequence(
                candles, interval_ms=900000, now_ms=35 * 900000 + 1000
            )

if __name__ == "__main__":
    unittest.main()
