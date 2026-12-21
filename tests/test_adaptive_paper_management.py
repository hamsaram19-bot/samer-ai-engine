import unittest
from unittest.mock import patch

from app.adaptive_paper_management import manage_paper_position, PAPER_INTERVAL_MS


def candles_for(now_ms):
    count = 40
    last_open = (now_ms // PAPER_INTERVAL_MS - 1) * PAPER_INTERVAL_MS
    start = last_open - (count - 1) * PAPER_INTERVAL_MS
    rows = []
    for index in range(count):
        close = 100.0 + index * 0.1
        rows.append({
            "time": start + index * PAPER_INTERVAL_MS,
            "open": close - 0.05,
            "high": close + 0.2,
            "low": close - 0.2,
            "close": close,
            "volume": 100.0,
        })
    return rows


def position(side="LONG"):
    return {
        "symbol": "BTC-SWAP-USDT",
        "side": side,
        "entry_price": 100.0,
        "quantity": 1.0,
        "stop_loss": 98.0 if side == "LONG" else 102.0,
        "take_profit": 104.0 if side == "LONG" else 96.0,
    }


class AdaptivePaperManagementTests(unittest.TestCase):
    def setUp(self):
        self.now_ms = 1_800_000_000_000
        self.candles = candles_for(self.now_ms)

    def test_stale_candles_fail_closed_to_hold(self):
        result = manage_paper_position(
            position(), mark_price=103, candles=self.candles,
            now_ms=self.now_ms + 10 * PAPER_INTERVAL_MS,
        )
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["exchange_mutations"], 0)

    def test_opposite_trend_closes_only_after_two_confirmed_closed_candles(self):
        with patch("app.adaptive_paper_management.calculate_atr_from_closed_candles", return_value=1.0), \
             patch("app.adaptive_paper_management.derive_closed_candle_trend", return_value={
                 "trend": "SHORT", "trend_strength": 0.8,
                 "closed_candle_confirmations": 2,
             }):
            result = manage_paper_position(
                position("LONG"), mark_price=99, candles=self.candles,
                now_ms=self.now_ms,
            )
        self.assertEqual(result["action"], "CLOSE_AND_REEVALUATE")
        self.assertFalse(result["allow_reverse_entry"])
        self.assertTrue(result["reverse_entry_requires_confirmed_close"])
        self.assertEqual(result["exchange_mutations"], 0)

    def test_same_direction_trailing_update_only_tightens_stop(self):
        with patch("app.adaptive_paper_management.calculate_atr_from_closed_candles", return_value=1.0), \
             patch("app.adaptive_paper_management.derive_closed_candle_trend", return_value={
                 "trend": "LONG", "trend_strength": 0.8,
                 "closed_candle_confirmations": 2,
             }):
            result = manage_paper_position(
                position("LONG"), mark_price=103, candles=self.candles,
                now_ms=self.now_ms,
            )
        self.assertEqual(result["action"], "UPDATE_PROTECTION")
        self.assertGreaterEqual(float(result["stop_loss"]), 98.0)
        self.assertGreaterEqual(float(result["take_profit"]), 104.0)
        self.assertEqual(result["exchange_mutations"], 0)

    def test_one_confirmation_does_not_close_on_opposite_trend(self):
        with patch("app.adaptive_paper_management.calculate_atr_from_closed_candles", return_value=1.0), \
             patch("app.adaptive_paper_management.derive_closed_candle_trend", return_value={
                 "trend": "SHORT", "trend_strength": 0.9,
                 "closed_candle_confirmations": 1,
             }):
            result = manage_paper_position(
                position("LONG"), mark_price=99, candles=self.candles,
                now_ms=self.now_ms,
            )
        self.assertEqual(result["action"], "HOLD")

    def test_incomplete_position_fails_closed(self):
        result = manage_paper_position(
            {"side": "LONG"}, mark_price=99, candles=self.candles,
            now_ms=self.now_ms,
        )
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["reason"], "invalid_or_unverified_inputs")


if __name__ == "__main__":
    unittest.main()
