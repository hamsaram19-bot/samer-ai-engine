import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app import main


class Live15mPositionMonitorWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def _stop_after_one_cycle(self):
        async def stop(_seconds):
            raise asyncio.CancelledError
        return stop

    async def test_bad_symbol_candle_marks_snapshot_degraded_not_stale_success(self):
        position = SimpleNamespace(symbol="BTC-SWAP-USDT", side="LONG")
        async def positions():
            return [position]
        async def candles(*_args, **_kwargs):
            return [{"time": 1}]
        async def stop(_seconds):
            raise asyncio.CancelledError

        with (
            patch.object(main, "_live_strategy_execution_enabled", return_value=True),
            patch.object(main, "get_live_open_positions_readonly", side_effect=positions),
            patch.object(main, "fetch_closed_futures_mark_price_candles", side_effect=candles),
            patch.object(main, "candle_sequence_quality", side_effect=ValueError("bad_sequence")),
            patch.object(main.asyncio, "sleep", side_effect=stop),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await main.live_15m_position_monitor_background_worker()

        snapshot = main.PAPER["live_15m_position_monitor"]
        self.assertEqual(snapshot["status"], "DEGRADED")
        self.assertEqual(snapshot["positions_seen"], 1)
        self.assertEqual(snapshot["positions_unavailable"], 1)
        self.assertEqual(snapshot["rows"][0]["status"], "15M_MARKET_DATA_UNAVAILABLE")
        self.assertTrue(snapshot["read_only"])
        self.assertFalse(snapshot["forced_time_exit"])

    async def test_failed_position_read_replaces_old_snapshot_with_unavailable_marker(self):
        main.PAPER["live_15m_position_monitor"] = {
            "status": "OK",
            "checked_at": "2026-12-24T00:00:00+00:00",
        }
        async def positions():
            raise RuntimeError("exchange_read_failed")
        async def stop(_seconds):
            raise asyncio.CancelledError

        with (
            patch.object(main, "_live_strategy_execution_enabled", return_value=True),
            patch.object(main, "get_live_open_positions_readonly", side_effect=positions),
            patch.object(main.asyncio, "sleep", side_effect=stop),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await main.live_15m_position_monitor_background_worker()

        snapshot = main.PAPER["live_15m_position_monitor"]
        self.assertEqual(snapshot["status"], "UNAVAILABLE")
        self.assertEqual(snapshot["last_successful_checked_at"], "2026-12-24T00:00:00+00:00")
        self.assertEqual(snapshot["error"], "RuntimeError")
        self.assertTrue(snapshot["read_only"])
        self.assertFalse(snapshot["forced_time_exit"])


if __name__ == "__main__":
    unittest.main()
