import unittest

from app.adaptive_strategy_engine import select_regime_aware_strategy


def bars_trending_up():
    return [
        {"time": i * 900000, "open": 100+i*0.4, "high": 100.5+i*0.4,
         "low": 99.8+i*0.4, "close": 100.3+i*0.4, "volume": 100}
        for i in range(70)
    ]


def bars_breakout():
    rows = []
    for i in range(70):
        base = 100.0 + (0.03 if i % 2 else -0.03)
        rows.append({
            "time": i * 900000, "open": base, "high": base + 0.1,
            "low": base - 0.1, "close": base, "volume": 100,
        })
    rows[-1].update({"open": 100.0, "high": 100.2, "low": 99.95,
                     "close": 100.15, "volume": 250})
    return rows


class AdaptiveStrategyEngineTests(unittest.TestCase):
    def test_trend_regime_selects_trend_following(self):
        result = select_regime_aware_strategy(bars_trending_up())
        self.assertEqual(result["regime"], "TRENDING")
        self.assertEqual(result["strategy_id"], "TREND_FOLLOWING")
        self.assertEqual(result["side"], "LONG")
        self.assertFalse(result["score_is_probability"])

    def test_transition_regime_selects_confirmed_breakout(self):
        result = select_regime_aware_strategy(bars_breakout())
        self.assertEqual(result["strategy_id"], "BREAKOUT")
        self.assertEqual(result["side"], "LONG")

    def test_short_history_and_bad_ohlc_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "insufficient_closed_candles"):
            select_regime_aware_strategy(bars_trending_up()[:30])
        invalid = bars_trending_up()
        invalid[-1]["high"] = 1
        with self.assertRaisesRegex(ValueError, "invalid_ohlc_geometry"):
            select_regime_aware_strategy(invalid)

    def test_non_15m_and_gapped_candles_are_rejected(self):
        misaligned = bars_trending_up()
        misaligned[-1]["time"] += 60_000
        with self.assertRaisesRegex(ValueError, "invalid_or_non_15m_candle_time"):
            select_regime_aware_strategy(misaligned)

        gapped = bars_trending_up()
        gapped[-1]["time"] += 900_000
        with self.assertRaisesRegex(ValueError, "incomplete_15m_candle_history"):
            select_regime_aware_strategy(gapped)

    def test_duplicate_or_reversed_timestamps_are_rejected(self):
        invalid = bars_trending_up()
        invalid[-1]["time"] = invalid[-2]["time"]
        with self.assertRaisesRegex(ValueError, "invalid_or_non_15m_candle_time"):
            select_regime_aware_strategy(invalid)


if __name__ == "__main__":
    unittest.main()
