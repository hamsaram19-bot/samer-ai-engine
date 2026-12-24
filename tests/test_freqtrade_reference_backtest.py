import unittest

from app.freqtrade_reference_backtest import (
    run_freqtrade_rsi_reference_backtest,
    compare_samer_to_freqtrade_reference,
    run_freqtrade_futures_sample_reference_backtest,
    _rsi_wilder,
    _rsi_wilder_series,
)


def falling_then_rising_candles():
    rows = []
    price = 100.0
    for index in range(120):
        if index < 15:
            next_price = price - 0.15
        else:
            next_price = price + 0.35
        rows.append({
            "time": index * 900000,
            "open": price,
            "high": max(price, next_price) + 0.1,
            "low": min(price, next_price) - 0.1,
            "close": next_price,
            "volume": 100.0,
        })
        price = next_price
    return rows


class FreqtradeReferenceBacktestTests(unittest.TestCase):
    def test_linear_rsi_series_matches_prefix_wilder_calculation(self):
        closes = [100.0 + ((index % 11) - 5) * 0.3 + index * 0.01 for index in range(250)]
        series = _rsi_wilder_series(closes)
        for index in range(14, len(closes)):
            self.assertAlmostEqual(series[index], _rsi_wilder(closes[:index + 1]), places=10)

    def test_reference_uses_documented_rsi_rules_and_next_bar_fills(self):
        candles = falling_then_rising_candles()
        result = run_freqtrade_rsi_reference_backtest(
            candles, minimum_oos_trades=1, max_holding_candles=20
        )
        self.assertEqual(result["mode"], "FREQTRADE_DOCUMENTED_RSI_REFERENCE_SAME_DATA_BACKTEST")
        self.assertIn("RSI<30 enter long", result["reference_strategy"])
        self.assertFalse(result["funding_coverage_verified"])
        self.assertGreater(len(result["trades"]), 0)
        first = result["trades"][0]
        self.assertGreater(first["entry_time"], first["signal_time"])
        self.assertGreater(first["fees_pct"], 0)
        self.assertGreater(first["slippage_pct"], 0)

    def test_official_freqtrade_futures_sample_reproduction_is_reported_separately(self):
        result = run_freqtrade_futures_sample_reference_backtest(
            falling_then_rising_candles(), minimum_oos_trades=1
        )
        self.assertEqual(
            result["mode"],
            "FREQTRADE_FSAMPLE_FUTURES_REFERENCE_SAME_DATA_BACKTEST",
        )
        self.assertIn("long and short", result["reference_strategy"])
        self.assertEqual(result["timeframe"], "15m adaptation of the upstream 1h sample")
        self.assertEqual(result["stoploss_pct"], 5.0)
        self.assertFalse(result["funding_coverage_verified"])

    def test_same_data_comparison_never_promotes_or_changes_live_execution(self):
        result = compare_samer_to_freqtrade_reference(
            falling_then_rising_candles(), minimum_oos_trades=1
        )
        self.assertEqual(result["mode"], "SAME_DATA_SAMER_VS_FREQTRADE_REFERENCE")
        self.assertTrue(result["same_candles"])
        self.assertTrue(result["same_fee_and_slippage_inputs"])
        self.assertTrue(result["same_funding_events"])
        self.assertFalse(result["funding_coverage_verified"])
        self.assertFalse(result["automatic_live_parameter_promotion"])
        self.assertFalse(result["live_execution_changed"])
        self.assertIn("native Freqtrade engine", result["warning"])
        self.assertIn("freqtrade_futures_sample_reference", result)
        self.assertIn("FSampleStrategy", result["freqtrade_futures_sample_reference"]["strategy"])

    def test_verified_funding_coverage_propagates_to_all_reference_results(self):
        candles = falling_then_rising_candles()
        result = compare_samer_to_freqtrade_reference(
            candles,
            funding_events=[{"time": candles[20]["time"], "rate": 0.0001, "period": "8H"}],
            funding_coverage_verified=True,
            minimum_oos_trades=1,
        )
        self.assertTrue(result["funding_coverage_verified"])
        self.assertTrue(result["samer"]["validation"]["funding_coverage_verified"])
        self.assertTrue(result["freqtrade_reference"]["validation"]["funding_coverage_verified"])
        self.assertTrue(result["freqtrade_futures_sample_reference"]["validation"]["funding_coverage_verified"])
        self.assertEqual(
            result["comparison_validity"],
            "SCREENING_ONLY_UNTIL_ADEQUATE_OOS_SAMPLE",
        )

    def test_rejects_bad_candle_time_sequence(self):
        candles = falling_then_rising_candles()
        candles[30]["time"] += 900000
        with self.assertRaisesRegex(ValueError, "backtest_requires_contiguous_15m_candles"):
            run_freqtrade_rsi_reference_backtest(candles)


if __name__ == "__main__":
    unittest.main()
