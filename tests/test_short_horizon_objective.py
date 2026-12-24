import unittest

from app.short_horizon_objective import evaluate_15m_trade_objective


def trending_bars(direction=1):
    rows = []
    for i in range(70):
        close = 100 + direction * i * 0.25
        rows.append({
            "time": i * 900000,
            "open": close - direction * 0.05,
            "high": close + 0.12,
            "low": close - 0.12,
            "close": close,
            "volume": 100,
        })
    return rows


class ShortHorizonObjectiveTests(unittest.TestCase):
    def test_long_target_is_bounded_to_one_15m_atr(self):
        result = evaluate_15m_trade_objective(
            trending_bars(), side="LONG", entry_price=118.0,
            strategy_id="TREND_FOLLOWING", setup_score=0.8,
        )
        self.assertEqual(result["status"], "15M_EDGE_PRESENT")
        self.assertEqual(result["horizon_minutes"], 15)
        self.assertGreater(result["target_price"], 118.0)
        self.assertLessEqual(result["expected_move_atr"], 0.75)
        self.assertFalse(result["score_is_probability"])

    def test_short_direction_is_respected(self):
        result = evaluate_15m_trade_objective(
            trending_bars(-1), side="SHORT", entry_price=83.0,
            strategy_id="TREND_FOLLOWING", setup_score=0.8,
        )
        self.assertEqual(result["status"], "15M_EDGE_PRESENT")
        self.assertLess(result["target_price"], 83.0)

    def test_opposing_slope_cannot_inflate_target_when_recent_turn_is_positive(self):
        closes = [110.0] * 62 + [110.0, 108.0, 106.0, 104.0, 102.0, 101.9, 102.0, 102.1]
        rows = []
        for i, close in enumerate(closes):
            rows.append({
                "time": i * 900000,
                "open": close,
                "high": close + 0.1,
                "low": close - 0.1,
                "close": close,
                "volume": 100,
            })
        result = evaluate_15m_trade_objective(
            rows, side="LONG", entry_price=102.1,
            strategy_id="TREND_FOLLOWING", setup_score=0.8,
        )
        self.assertEqual(result["status"], "15M_EDGE_PRESENT")
        self.assertLess(result["signed_slope_atr"], 0)
        self.assertGreater(result["signed_return_3bar_atr"], 0)
        self.assertEqual(result["expected_move_atr"], 0.3)

    def test_opposed_direction_has_no_15m_edge(self):
        result = evaluate_15m_trade_objective(
            trending_bars(-1), side="LONG", entry_price=83.0,
            strategy_id="TREND_FOLLOWING", setup_score=0.8,
        )
        self.assertEqual(result["status"], "WEAK_15M_DIRECTIONAL_EDGE")
        self.assertIsNone(result["target_price"])

    def test_rejects_gaps_in_15m_candle_history(self):
        rows = trending_bars()
        rows[35]["time"] += 900000
        with self.assertRaisesRegex(ValueError, "incomplete_15m_objective_history"):
            evaluate_15m_trade_objective(rows, side="LONG", entry_price=100)

    def test_rejects_close_outside_15m_ohlc_range(self):
        rows = trending_bars()
        rows[-1]["close"] = rows[-1]["high"] + 0.01
        with self.assertRaisesRegex(ValueError, "invalid_objective_candle_geometry"):
            evaluate_15m_trade_objective(rows, side="LONG", entry_price=100)

    def test_bad_history_and_side_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "invalid_objective_side"):
            evaluate_15m_trade_objective(trending_bars(), side="BOTH", entry_price=100)
        with self.assertRaisesRegex(ValueError, "insufficient_15m_objective_history"):
            evaluate_15m_trade_objective(trending_bars()[:20], side="LONG", entry_price=100)


if __name__ == "__main__":
    unittest.main()
