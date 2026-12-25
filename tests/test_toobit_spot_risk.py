import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path

from app.toobit_spot_risk import SQLiteSpotRiskState, SpotRiskStateError


class SpotRiskStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "spot-risk.sqlite"
        self.risk = SQLiteSpotRiskState(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def snap(self, sid, at, equity, exposures=()):
        return self.risk.record_snapshot(snapshot_id=sid, timestamp=at,
                                         equity=equity, exposures=list(exposures))

    def test_uninitialized_state_fails_closed(self):
        result = self.risk.evaluate()
        self.assertFalse(result["ready"])
        self.assertFalse(result["eligible"])
        self.assertEqual(result["sizing_multiplier"], "0")

    def test_daily_drawdown_soft_limit_reduces_size(self):
        t = datetime(2026, 12, 25, 10, tzinfo=timezone.utc)
        self.snap("a", t, "1000")
        self.snap("b", t + timedelta(minutes=5), "970")
        result = self.risk.evaluate()
        self.assertTrue(result["eligible"])
        self.assertEqual(result["sizing_multiplier"], "0.5")
        self.assertEqual(result["reason"], "SPOT_RISK_REDUCED")

    def test_daily_drawdown_hard_limit_blocks_entries(self):
        t = datetime(2026, 12, 25, 10, tzinfo=timezone.utc)
        self.snap("a", t, "1000")
        self.snap("b", t + timedelta(minutes=5), "949")
        result = self.risk.evaluate()
        self.assertFalse(result["eligible"])
        self.assertEqual(result["reason"], "SPOT_DAILY_DRAWDOWN_HARD_LIMIT")

    def test_peak_drawdown_persists_across_day_boundary(self):
        t = datetime(2026, 12, 25, 23, 50, tzinfo=timezone.utc)
        self.snap("a", t, "1200")
        self.snap("b", t + timedelta(minutes=20), "1050")
        result = self.risk.evaluate(daily_drawdown_hard_pct=20, peak_drawdown_hard_pct=12)
        self.assertFalse(result["eligible"])
        self.assertIn("SPOT_PEAK_DRAWDOWN_HARD_LIMIT", result["reason"])

    def test_correlated_cluster_exposure_reduces_or_blocks(self):
        t = datetime(2026, 12, 25, 10, tzinfo=timezone.utc)
        self.snap("a", t, "1000", [
            {"symbol": "BTCUSDT", "cluster": "L1", "notional_quote": "200"},
            {"symbol": "ETHUSDT", "cluster": "L1", "notional_quote": "160"},
        ])
        result = self.risk.evaluate()
        self.assertEqual(result["sizing_multiplier"], "0.5")
        self.snap("b", t + timedelta(minutes=5), "1000", [
            {"symbol": "BTCUSDT", "cluster": "L1", "notional_quote": "300"},
            {"symbol": "ETHUSDT", "cluster": "L1", "notional_quote": "210"},
        ])
        result = self.risk.evaluate()
        self.assertFalse(result["eligible"])
        self.assertIn("SPOT_CORRELATED_CLUSTER_HARD_LIMIT", result["reason"])

    def test_stale_snapshots_rejected(self):
        t = datetime(2026, 12, 25, 10, tzinfo=timezone.utc)
        self.snap("a", t, "1000")
        with self.assertRaisesRegex(SpotRiskStateError, "stale"):
            self.snap("b", t, "990")

    def test_naive_timestamp_rejected(self):
        with self.assertRaisesRegex(SpotRiskStateError, "timezone_aware"):
            self.snap("a", datetime(2026, 12, 25, 10), "1000")

    def test_duplicate_exposure_symbol_rejected(self):
        t = datetime(2026, 12, 25, 10, tzinfo=timezone.utc)
        with self.assertRaisesRegex(SpotRiskStateError, "duplicate"):
            self.snap("a", t, "1000", [
                {"symbol": "BTCUSDT", "cluster": "L1", "notional_quote": "100"},
                {"symbol": "BTCUSDT", "cluster": "L1", "notional_quote": "100"},
            ])

    def test_invalid_threshold_order_rejected(self):
        with self.assertRaisesRegex(SpotRiskStateError, "thresholds_out_of_bounds"):
            self.risk.evaluate(daily_drawdown_soft_pct=5, daily_drawdown_hard_pct=3)

    def test_state_survives_restart(self):
        t = datetime(2026, 12, 25, 10, tzinfo=timezone.utc)
        self.snap("a", t, "1000")
        reopened = SQLiteSpotRiskState(self.path)
        result = reopened.evaluate()
        self.assertTrue(result["ready"])
        self.assertEqual(result["snapshot_id"], "a")


if __name__ == "__main__":
    unittest.main()
