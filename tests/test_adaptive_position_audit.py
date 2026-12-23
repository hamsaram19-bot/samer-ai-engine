import unittest
from unittest.mock import patch

from app.adaptive_position_audit import audit_adaptive_positions


def rising_candles():
    return [{"time": i * 900000, "close": 100 + i * 1.5} for i in range(40)]


def falling_candles():
    return [{"time": i * 900000, "close": 160 - i * 1.5} for i in range(40)]


def confirmed_reversal_timeframes(direction="SHORT"):
    closes = [103, 102, 101] if direction == "SHORT" else [101, 102, 103]
    fast, slow = ("99", "100") if direction == "SHORT" else ("101", "100")
    return {
        tf: {
            "fast_ema": fast, "slow_ema": slow, "adx": "35",
            "volume_ratio": "1.5", "closed_closes": closes,
            "age_seconds": age,
        }
        for tf, age in (("5m", 10), ("15m", 20), ("1h", 30))
    }


def protected_position(**overrides):
    position = {
        "contracts": "1", "available_contracts": "1",
        "protection_verified": True,
    }
    position.update(overrides)
    return position


class AdaptivePositionAuditTests(unittest.TestCase):
    def test_opposite_confirmed_trend_is_candidate_only(self):
        result = audit_adaptive_positions(
            [protected_position(symbol="BTCUSDT", side="LONG", average_price="150",
              mark_price="100", stop_loss="95", take_profit="170",
              unrealized_pnl="-2")],
            {"BTCUSDT": {
                "candles": falling_candles(), "atr": "1", "interval_ms": 900000,
                "now_ms": 40 * 900000 + 1000,
                "reversal_timeframes": confirmed_reversal_timeframes("SHORT"),
                "spread_pct": "0.02", "funding_rate_pct": "0.01",
            }},
        )
        self.assertEqual(result["close_and_reevaluate_candidates"], 1)
        self.assertEqual(result["exchange_mutations"], 0)
        self.assertFalse(result["results"][0]["allow_reverse_entry"])
        self.assertEqual(
            result["results"][0]["reversal_signal_quality"]["status"], "CONFIRMED"
        )
        self.assertEqual(
            result["results"][0]["reversal_signal_quality"]["timeframe_directions"],
            {"5m": "SHORT", "15m": "SHORT", "1h": "SHORT"},
        )


    def test_opposite_trend_without_multitimeframe_evidence_is_held(self):
        result = audit_adaptive_positions(
            [protected_position(symbol="BTCUSDT", side="LONG", average_price="150",
              mark_price="100", stop_loss="95", take_profit="170")],
            {"BTCUSDT": {"candles": falling_candles(), "atr": "1",
                         "interval_ms": 900000, "now_ms": 40 * 900000 + 1000}},
        )
        self.assertEqual(result["hold"], 1)
        self.assertEqual(result["close_and_reevaluate_candidates"], 0)
        self.assertEqual(result["results"][0]["reason"], "multi_timeframe_reversal_evidence_unavailable")
        self.assertEqual(result["exchange_mutations"], 0)

    def test_weak_opposite_trend_still_tightens_protection_without_reversal_evidence(self):
        weak = {"trend": "SHORT", "closed_candle_confirmations": 1, "trend_strength": 0.3}
        with patch("app.adaptive_position_audit.derive_closed_candle_trend", return_value=weak):
            result = audit_adaptive_positions(
                [protected_position(symbol="BTCUSDT", side="LONG", average_price="100",
                  mark_price="104", stop_loss="99", take_profit="110")],
                {"BTCUSDT": {"candles": rising_candles(), "atr": "1",
                             "interval_ms": 900000, "now_ms": 40 * 900000 + 1000}},
            )
        self.assertEqual(result["update_protection_candidates"], 1)
        self.assertEqual(result["close_and_reevaluate_candidates"], 0)

    def test_missing_market_data_fails_closed(self):
        result = audit_adaptive_positions(
            [protected_position(symbol="ETHUSDT", side="LONG", average_price="100", mark_price="101")],
            {},
        )
        self.assertEqual(result["hold"], 1)
        self.assertEqual(result["results"][0]["action"], "HOLD")

    def test_favorable_trend_can_propose_protection_update_only(self):
        result = audit_adaptive_positions(
            [protected_position(symbol="BTCUSDT", side="LONG", average_price="100",
              mark_price="104", stop_loss="99", take_profit="110")],
            {"BTCUSDT": {"candles": rising_candles(), "atr": "1", "interval_ms": 900000, "now_ms": 40 * 900000 + 1000}},
        )
        self.assertEqual(result["update_protection_candidates"], 1)
        self.assertEqual(result["exchange_mutations"], 0)
        self.assertTrue(result["results"][0]["proposed_stop_loss"])

    def test_invalid_position_is_held(self):
        result = audit_adaptive_positions([{"symbol": "BTCUSDT", "side": "BOTH"}], {})
        self.assertEqual(result["hold"], 1)



    def test_stale_candles_fail_closed_inside_audit(self):
        result = audit_adaptive_positions(
            [protected_position(symbol="BTCUSDT", side="LONG", average_price="100", mark_price="101")],
            {"BTCUSDT": {"candles": rising_candles(), "atr": "1",
                         "interval_ms": 900000, "now_ms": 45 * 900000}},
        )
        self.assertEqual(result["hold"], 1)
        self.assertEqual(result["exchange_mutations"], 0)

if __name__ == "__main__":
    unittest.main()
