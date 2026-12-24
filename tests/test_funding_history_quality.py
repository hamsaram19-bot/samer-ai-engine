import unittest

from app.funding_history_quality import assess_funding_history_coverage


class FundingHistoryQualityTests(unittest.TestCase):
    def candles(self, count=120):
        return [
            {"time": 1_700_000_000_000 + index * 900_000, "open": 100, "high": 101, "low": 99, "close": 100, "volume": 1}
            for index in range(count)
        ]

    def events(self, stamps):
        return [
            {"time": stamp, "rate": 0.0001, "period": "8H"}
            for stamp in stamps
        ]

    def test_verifies_complete_eight_hour_settlement_cadence(self):
        candles = self.candles()
        start = candles[0]["time"]
        end = candles[-1]["time"] + 900_000
        result = assess_funding_history_coverage(
            candles, self.events([start + 6*3600000, start + 14*3600000, start + 22*3600000, end])
        )
        self.assertTrue(result["verified"])
        self.assertEqual(result["period"], "8H")
        self.assertEqual(result["reason"], "COMPLETE_REGULAR_SETTLEMENT_COVERAGE")

    def test_rejects_missing_settlement_and_boundary_gaps(self):
        candles = self.candles()
        start = candles[0]["time"]
        end = candles[-1]["time"] + 900_000
        missing = assess_funding_history_coverage(
            candles, self.events([start + 6*3600000, start + 22*3600000, end])
        )
        boundary = assess_funding_history_coverage(
            candles, self.events([start + 18*3600000, start + 26*3600000])
        )
        self.assertFalse(missing["verified"])
        self.assertEqual(missing["reason"], "MISSING_OR_IRREGULAR_SETTLEMENTS")
        self.assertFalse(boundary["verified"])

    def test_rejects_unknown_period_or_insufficient_events(self):
        candles = self.candles()
        start = candles[0]["time"]
        events = [
            {"time": start + 6*3600000, "rate": 0.0001, "period": "UNKNOWN"},
            {"time": start + 14*3600000, "rate": 0.0001, "period": "UNKNOWN"},
        ]
        self.assertFalse(assess_funding_history_coverage(candles, events)["verified"])
        self.assertFalse(assess_funding_history_coverage(candles, events[:1])["verified"])


if __name__ == "__main__":
    unittest.main()
