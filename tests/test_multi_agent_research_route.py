import asyncio
import math
import os
import time
import unittest
from unittest.mock import AsyncMock, patch

from app import main


def closed_candles(interval_ms: int, now_ms: int) -> list[dict]:
    end = (now_ms // interval_ms) * interval_ms
    start = end - 100 * interval_ms
    rows = []
    for i in range(100):
        close = 100.0 + 0.2 * i + 0.6 * math.sin(i * math.pi / 2 + math.pi / 4)
        previous = rows[-1]["close"] if rows else close - 0.2
        rows.append({
            "time": start + i * interval_ms,
            "open": previous,
            "high": max(previous, close) + 0.5,
            "low": min(previous, close) - 0.5,
            "close": close,
            "volume": 100.0 + (i % 7) * 3.0,
        })
    return rows


class MultiAgentReadOnlyRouteTests(unittest.TestCase):
    def test_authenticated_route_builds_analysis_without_order_mutations(self):
        now_ms = int(time.time() * 1000)
        candle_map = {
            "5m": closed_candles(300_000, now_ms),
            "15m": closed_candles(900_000, now_ms),
            "1h": closed_candles(3_600_000, now_ms),
        }

        async def fetch_candles(symbol, interval, limit=100):
            return candle_map[interval]

        async def optional_get(path):
            if "fundingRate" in path:
                return [{"symbol": "BTC-SWAP-USDT", "rate": "0.0001"}]
            if "/depth?" in path:
                return {
                    "t": int(time.time() * 1000),
                    "b": [["100", "8"], ["99.9", "4"]],
                    "a": [["100.1", "3"], ["100.2", "2"]],
                }
            if "openInterest" in path:
                return [{"symbol": "BTC-SWAP-USDT", "size": "1000"}]
            return None

        async def portfolio_reader(*, response, authorization):
            return {
                "status": "complete",
                "wallet_balance_usdt": 1000.0,
                "available_margin_usdt": 900.0,
                "order_margin_usdt": 0.0,
                "positions": [],
            }

        with patch.object(main, "_require_internal_admin") as auth, \
             patch.object(main, "toobit_futures_symbol", return_value="BTC-SWAP-USDT"), \
             patch.object(main, "fetch_closed_futures_mark_price_candles", side_effect=fetch_candles), \
             patch.object(main, "optional_toobit_get", side_effect=optional_get), \
             patch.object(main, "parse_open_interest_value", return_value=1000.0), \
             patch.object(main, "update_oi_history", return_value={
                 "oi_change_pct": 0.5, "sample_gap_ms": 600_000
             }), \
             patch.object(main, "read_live_portfolio_analytics", new=AsyncMock(side_effect=portfolio_reader)), \
             patch.dict(os.environ, {
                 "SAMER_RESEARCH_PER_TRADE_RISK_PCT": "0.0025",
                 "SAMER_RESEARCH_MAX_OPEN_RISK_PCT": "0.01",
             }, clear=False):
            result = asyncio.run(
                main.toobit_multi_agent_research_readonly(
                    "BTC-SWAP-USDT", authorization="Bearer test-token"
                )
            )

        auth.assert_called_once_with("Bearer test-token")
        self.assertEqual(result["engine"], "SAMER_MULTI_AGENT_RESEARCH")
        self.assertEqual(result["endpoint_mode"], "AUTHENTICATED_READ_ONLY")
        self.assertEqual(result["execution_authority"], "NONE")
        self.assertFalse(result["live_order_submitted"])
        self.assertFalse(result["reverse_entries_allowed"])
        self.assertEqual(result["data_quality"]["candle_counts"], {
            "5m": 100, "15m": 100, "1h": 100
        })
        self.assertTrue(result["data_quality"]["risk_policy_configured"])
        self.assertEqual(result["data_quality"]["portfolio_position_count"], 0)
        self.assertEqual(len(result["agents"]), 4)


if __name__ == "__main__":
    unittest.main()
