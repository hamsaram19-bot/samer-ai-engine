import unittest

from app.reversal_market_evidence import build_reversal_timeframe_evidence


def candles(interval_ms, count=60, rising=True):
    rows = []
    for i in range(count):
        close = 100 + i * 0.2 if rising else 120 - i * 0.2
        rows.append({
            "time": i * interval_ms,
            "open": close - 0.1, "high": close + 0.3,
            "low": close - 0.3, "close": close,
            "volume": 100 + i,
        })
    return rows


class ReversalMarketEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.now_ms = 60 * 3_600_000 + 1_000
        self.data = {
            "5m": candles(300_000),
            "15m": candles(900_000),
            "1h": candles(3_600_000),
        }
        # Use interval-aligned clocks per timeframe in individual tests.

    def test_builds_closed_three_timeframe_metrics(self):
        now = 60 * 3_600_000 + 1_000
        data = {
            "5m": candles(300_000),
            "15m": candles(900_000),
            "1h": candles(3_600_000),
        }
        result = build_reversal_timeframe_evidence(data, now_ms=now)
        self.assertEqual(set(result), {"5m", "15m", "1h"})
        for row in result.values():
            self.assertGreater(row["fast_ema"], row["slow_ema"])
            self.assertGreaterEqual(row["adx"], 0)
            self.assertGreater(row["volume_ratio"], 0)
            self.assertEqual(len(row["closed_closes"]), 3)

    def test_rejects_missing_timeframe(self):
        with self.assertRaisesRegex(ValueError, "exact_5m_15m_1h"):
            build_reversal_timeframe_evidence({"5m": [], "15m": []}, now_ms=1)

    def test_rejects_candle_gap(self):
        data = {
            "5m": candles(300_000),
            "15m": candles(900_000),
            "1h": candles(3_600_000),
        }
        data["5m"][20]["time"] += 300_000
        with self.assertRaisesRegex(ValueError, "invalid_5m_candle_sequence"):
            build_reversal_timeframe_evidence(data, now_ms=60 * 3_600_000 + 1_000)

    def test_rejects_zero_volume_baseline(self):
        data = {
            "5m": candles(300_000),
            "15m": candles(900_000),
            "1h": candles(3_600_000),
        }
        for row in data["15m"][-21:-1]:
            row["volume"] = 0
        with self.assertRaisesRegex(ValueError, "invalid_15m_volume_baseline"):
            build_reversal_timeframe_evidence(data, now_ms=60 * 3_600_000 + 1_000)


if __name__ == "__main__":
    unittest.main()
