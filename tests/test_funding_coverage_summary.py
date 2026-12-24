import unittest
from datetime import datetime, timezone

from app.main import funding_coverage_summary


HOUR = 3_600_000
CANDLE = 900_000


def candles(count=40, start_ms=1_800_000_000_000):
    return [{"time": start_ms + i * CANDLE} for i in range(count)]


def events(start_ms, period_hours=8, count=10, *, periods=None):
    rows = []
    for i in range(count):
        period = periods[i] if periods else f"{period_hours}H"
        rows.append({
            "time": start_ms + i * period_hours * HOUR,
            "rate": 0.0001,
            "period": period,
        })
    return rows


class FundingCoverageSummaryTests(unittest.TestCase):
    def test_verifies_complete_period_and_settlement_sequence(self):
        bars = candles()
        start = bars[0]["time"]
        funding = events(start - 8 * HOUR, count=4)
        result = funding_coverage_summary(bars, funding)
        self.assertEqual(result["coverage_completeness"], "verified_complete")
        self.assertEqual(result["status"], "verified_complete")
        self.assertTrue(result["verification"]["verified"])
        self.assertEqual(result["verification"]["period"], "8H")

    def test_missing_settlement_fails_closed(self):
        bars = candles()
        start = bars[0]["time"]
        funding = events(start - 4 * HOUR, period_hours=4, count=5)
        funding.pop(2)
        result = funding_coverage_summary(bars, funding)
        self.assertEqual(result["coverage_completeness"], "unverified")
        self.assertEqual(result["verification"]["reason"], "missing_or_irregular_settlement")

    def test_period_change_inside_window_fails_closed(self):
        bars = candles()
        start = bars[0]["time"]
        funding = [
            {"time": start - 8 * HOUR, "rate": 0.0001, "period": "8H"},
            {"time": start, "rate": 0.0001, "period": "8H"},
            {"time": start + 8 * HOUR, "rate": 0.0001, "period": "4H"},
        ]
        result = funding_coverage_summary(bars, funding)
        self.assertEqual(result["coverage_completeness"], "unverified")
        self.assertEqual(result["verification"]["reason"], "funding_period_changed_inside_window")

    def test_no_prior_anchor_or_missing_terminal_settlement_fails_closed(self):
        bars = candles()
        start = bars[0]["time"]
        no_anchor = events(start + 8 * HOUR, count=4)
        result = funding_coverage_summary(bars, no_anchor)
        self.assertEqual(result["verification"]["reason"], "no_settlement_before_trade_window")

        missing_terminal = events(start - 8 * HOUR, count=2)
        result = funding_coverage_summary(bars, missing_terminal)
        self.assertEqual(result["verification"]["reason"], "missing_terminal_settlement")

    def test_invalid_source_rows_fail_closed(self):
        bars = candles()
        start = bars[0]["time"]
        funding = events(start - 8 * HOUR, count=4)
        result = funding_coverage_summary(bars, funding, invalid_event_count=1)
        self.assertEqual(result["verification"]["reason"], "invalid_or_insufficient_source")


if __name__ == "__main__":
    unittest.main()
