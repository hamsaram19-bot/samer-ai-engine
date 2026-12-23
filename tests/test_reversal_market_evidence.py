import unittest

from app.reversal_market_evidence import build_reversal_timeframe_evidence


def candles(interval_ms, now_ms, count=60, rising=True):
    rows = []
    start = (now_ms // interval_ms - count) * interval_ms
    for i in range(count):
        close = 100 + i * 0.2 if rising else 120 - i * 0.2
        rows.append({
            "time": start + i * interval_ms,
            "open": close - 0.1, "high": close + 0.3,
            "low": close - 0.3, "close": close,
            "volume": 100 + i,
        })
    return rows


class ReversalMarketEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.now_ms = 60 * 3_600_000 + 1_000

    def _data(self):
        return {
            "5m": candles(300_000, self.now_ms),
            "15m": candles(900_000, self.now_ms),
            "1h": candles(3_600_000, self.now_ms),
        }

    def test_builds_closed_three_timeframe_metrics(self):
        result = build_reversal_timeframe_evidence(self._data(), now_ms=self.now_ms)
        self.assertEqual(set(result), {"5m", "15m", "1h"})
        for row in result.values():
            self.assertGreater(row["fast_ema"], row["slow_ema"])
            self.assertGreaterEqual(row["adx"], 0)
            self.assertGreater(row["volume_ratio"], 0)
            self.assertEqual(len(row["closed_closes"]), 3)

    def test_rejects_missing_timeframe(self):
        with self.assertRaisesRegex(ValueError, "exact_5m_15m_1h"):
            build_reversal_timeframe_evidence({"5m": [], "15m": []}, now_ms=self.now_ms)

    def test_rejects_candle_gap(self):
        data = self._data()
        data["5m"][20]["time"] += 300_000
        with self.assertRaisesRegex(ValueError, "invalid_5m_candle_sequence"):
            build_reversal_timeframe_evidence(data, now_ms=self.now_ms)

    def test_rejects_zero_volume_baseline(self):
        data = self._data()
        for row in data["15m"][-21:-1]:
            row["volume"] = 0
        with self.assertRaisesRegex(ValueError, "invalid_15m_volume_baseline"):
            build_reversal_timeframe_evidence(data, now_ms=self.now_ms)

    def test_rejects_stale_latest_closed_candle(self):
        data = self._data()
        for row in data["5m"]:
            row["time"] -= 600_000
        with self.assertRaisesRegex(ValueError, "stale_5m_candles"):
            build_reversal_timeframe_evidence(data, now_ms=self.now_ms)

    def test_accepts_all_timeframes_near_the_end_of_an_hour(self):
        now_ms = 60 * 3_600_000 + 3_590_000
        data = {
            "5m": candles(300_000, now_ms),
            "15m": candles(900_000, now_ms),
            "1h": candles(3_600_000, now_ms),
        }
        result = build_reversal_timeframe_evidence(data, now_ms=now_ms)
        self.assertEqual(set(result), {"5m", "15m", "1h"})
        self.assertGreater(result["5m"]["age_seconds"], 240)
        self.assertGreater(result["15m"]["age_seconds"], 840)
        self.assertGreater(result["1h"]["age_seconds"], 3_500)

    def test_rejects_candle_older_than_interval_plus_grace(self):
        data = self._data()
        for row in data["1h"]:
            row["time"] -= 3_660_000
        with self.assertRaisesRegex(ValueError, "stale_1h_candles"):
            build_reversal_timeframe_evidence(data, now_ms=self.now_ms)

    def test_rejects_inconsistent_ohlc(self):
        data = self._data()
        data["15m"][-1]["high"] = data["15m"][-1]["close"] - 1
        with self.assertRaisesRegex(ValueError, "invalid_15m_ohlc"):
            build_reversal_timeframe_evidence(data, now_ms=self.now_ms)

    def test_rejects_nonfinite_volume(self):
        data = self._data()
        data["1h"][-1]["volume"] = float("nan")
        with self.assertRaisesRegex(ValueError, "invalid_1h_volume"):
            build_reversal_timeframe_evidence(data, now_ms=self.now_ms)

    def test_rejects_boolean_timestamp_and_prices(self):
        data = self._data()
        data["5m"][-1]["time"] = True
        with self.assertRaisesRegex(ValueError, "invalid_5m_candle_time"):
            build_reversal_timeframe_evidence(data, now_ms=self.now_ms)
        data = self._data()
        data["15m"][-1]["close"] = True
        with self.assertRaisesRegex(ValueError, "invalid_15m_close"):
            build_reversal_timeframe_evidence(data, now_ms=self.now_ms)


if __name__ == "__main__":
    unittest.main()
