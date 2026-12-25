import unittest

from app.adaptive_market_data import (
    build_adaptive_market_snapshot,
    toobit_quote_kline_symbol,
    summarize_traded_volume,
)


class AdaptiveMarketDataTests(unittest.TestCase):
    def candles(self, count=40):
        result = []
        for i in range(count):
            close = 100.0 + i
            result.append({
                "time": i * 900000,
                "open": close - 0.5,
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
                "volume": 10.0,
            })
        return result

    def test_converts_canonical_futures_symbol_to_quote_kline_symbol(self):
        self.assertEqual(toobit_quote_kline_symbol("BTC-SWAP-USDT"), "BTCUSDT")
        self.assertEqual(toobit_quote_kline_symbol("eth-swap-usdt"), "ETHUSDT")

    def test_rejects_unknown_kline_symbol_format(self):
        for symbol in ("BTCUSDT", "BTC-USDT", "../BTC-SWAP-USDT", ""):
            with self.subTest(symbol=symbol):
                with self.assertRaises(ValueError):
                    toobit_quote_kline_symbol(symbol)

    def test_summarizes_real_traded_volume(self):
        result = summarize_traded_volume([
            {"volume": 12.5}, {"volume": 0.0}, {"volume": 8.0},
        ])
        self.assertEqual(result["candles"], 3)
        self.assertEqual(result["nonzero_volume_candles"], 2)
        self.assertEqual(result["zero_volume_candles"], 1)
        self.assertEqual(result["max_base_volume"], 12.5)
        self.assertEqual(result["source"], "TOOBIT_USDT_M_CONTRACT_KLINE_BASE_VOLUME")

    def test_rejects_all_zero_mark_price_volume_as_unavailable(self):
        with self.assertRaisesRegex(ValueError, "toobit_contract_kline_volume_unavailable"):
            summarize_traded_volume([{"volume": 0.0}, {"volume": 0.0}])

    def test_rejects_invalid_traded_volume(self):
        for value in (None, True, float("nan"), -1.0):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "invalid_toobit_contract_kline_volume"):
                    summarize_traded_volume([{"volume": value}])

    def test_builds_fresh_closed_market_snapshot_and_atr(self):
        candles = self.candles()
        result = build_adaptive_market_snapshot(
            candles, interval_ms=900000, now_ms=40 * 900000 + 1000
        )
        self.assertTrue(result["read_only"])
        self.assertEqual(result["source"], "TOOBIT_PUBLIC_CLOSED_KLINES")
        self.assertEqual(result["candle_quality"]["candle_count"], 40)
        self.assertGreater(result["atr"], 0)

    def test_rejects_stale_or_gapped_candles(self):
        candles = self.candles()
        candles[-1]["time"] += 900000
        with self.assertRaises(ValueError):
            build_adaptive_market_snapshot(
                candles, interval_ms=900000, now_ms=41 * 900000 + 1000
            )
        candles = self.candles()
        with self.assertRaises(ValueError):
            build_adaptive_market_snapshot(
                candles, interval_ms=900000, now_ms=50 * 900000
            )

    def test_rejects_invalid_ohlc_even_when_timestamps_are_valid(self):
        candles = self.candles()
        candles[-1]["high"] = candles[-1]["low"] - 1
        with self.assertRaises(ValueError):
            build_adaptive_market_snapshot(
                candles, interval_ms=900000, now_ms=40 * 900000 + 1000
            )


if __name__ == "__main__":
    unittest.main()
