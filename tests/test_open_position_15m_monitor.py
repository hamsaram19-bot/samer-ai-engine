import unittest
from types import SimpleNamespace

from app.short_horizon_objective import evaluate_open_position_15m_monitor


def candles(direction=1):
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


class OpenPosition15mMonitorTests(unittest.TestCase):
    def test_monitor_returns_read_only_objective_for_long(self):
        position = SimpleNamespace(
            symbol="BTC-SWAP-USDT", side="LONG", mark_price=117.0,
            average_price=116.0, unrealized_pnl=2.5,
        )
        result = evaluate_open_position_15m_monitor(candles(), position)
        self.assertEqual(result["status"], "15M_EDGE_PRESENT")
        self.assertEqual(result["horizon_minutes"], 15)
        self.assertFalse(result["score_is_probability"])
        self.assertFalse(result["exchange_orders_mutated"])
        self.assertFalse(result["position_closed"])
        self.assertEqual(result["average_entry_price"], "116.0")

    def test_monitor_flags_opposed_direction_without_closing(self):
        position = SimpleNamespace(
            symbol="BTC-SWAP-USDT", side="LONG", mark_price=117.0,
            average_price=116.0, unrealized_pnl=-1.0,
        )
        result = evaluate_open_position_15m_monitor(candles(-1), position)
        self.assertEqual(result["status"], "WEAK_15M_DIRECTIONAL_EDGE")
        self.assertFalse(result["position_closed"])
        self.assertFalse(result["exchange_orders_mutated"])

    def test_monitor_rejects_invalid_position_identity(self):
        position = SimpleNamespace(
            symbol="BTC-SWAP-USDT", side="BOTH", mark_price=117.0,
            average_price=116.0, unrealized_pnl=0.0,
        )
        with self.assertRaisesRegex(ValueError, "invalid_open_position_identity"):
            evaluate_open_position_15m_monitor(candles(), position)


if __name__ == "__main__":
    unittest.main()
