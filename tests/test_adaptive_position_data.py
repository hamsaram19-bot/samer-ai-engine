from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.adaptive_position_data import run_read_only_adaptive_position_audit


class AdaptivePositionDataTests(unittest.IsolatedAsyncioTestCase):
    def _candles(self, now_ms: int):
        interval = 900_000
        last_open = (now_ms // interval - 1) * interval
        return [
            {"time": last_open - (29 - index) * interval,
             "open": 100.0 + index, "high": 101.0 + index,
             "low": 99.0 + index, "close": 100.0 + index, "volume": 1.0}
            for index in range(30)
        ]

    async def test_reads_positions_and_market_without_mutation(self):
        now_ms = 1_800_000_000_000
        position = SimpleNamespace(
            symbol="BTCUSDT", side="LONG", average_price="100",
            mark_price="130", unrealized_pnl="30",
            stop_loss="120", take_profit="150",
        )
        positions_reader = AsyncMock(return_value=[position])
        market_reader = AsyncMock(return_value={
            "candles": self._candles(now_ms), "atr": "2",
        })
        with patch("app.adaptive_position_data.time.time", return_value=now_ms / 1000):
            result = await run_read_only_adaptive_position_audit(
                positions_reader=positions_reader,
                market_reader=market_reader,
            )
        positions_reader.assert_awaited_once()
        market_reader.assert_awaited_once_with("BTCUSDT")
        self.assertEqual(result["mode"], "READ_ONLY_ADAPTIVE_AUDIT")
        self.assertEqual(result["exchange_mutations"], 0)

    async def test_existing_protection_legs_are_preserved_in_snapshot(self):
        now_ms = 1_800_000_000_000
        position = SimpleNamespace(
            symbol="BTCUSDT", side="LONG", average_price="100",
            mark_price="101", unrealized_pnl="1",
            stop_loss="105", take_profit="110",
        )
        positions_reader = AsyncMock(return_value=[position])
        market_reader = AsyncMock(return_value={
            "candles": self._candles(now_ms), "atr": "2",
        })
        with patch("app.adaptive_position_data.time.time", return_value=now_ms / 1000):
            result = await run_read_only_adaptive_position_audit(
                positions_reader=positions_reader,
                market_reader=market_reader,
            )
        self.assertEqual(result["hold"], 1)
        self.assertEqual(
            result["results"][0]["reason"],
            "existing_protection_not_bracketing_live_mark",
        )
        self.assertEqual(result["exchange_mutations"], 0)

    async def test_mapping_shaped_positions_are_normalized(self):
        now_ms = 1_800_000_000_000
        position = {
            "symbol": "BTCUSDT", "side": "LONG", "average_price": "100",
            "mark_price": "101", "unrealized_pnl": "1",
            "stop_loss": "90", "take_profit": "110",
        }
        positions_reader = AsyncMock(return_value=[position])
        market_reader = AsyncMock(return_value={
            "candles": self._candles(now_ms), "atr": "2",
        })
        with patch("app.adaptive_position_data.time.time", return_value=now_ms / 1000):
            result = await run_read_only_adaptive_position_audit(
                positions_reader=positions_reader,
                market_reader=market_reader,
            )
        self.assertEqual(result["positions"], 1)
        self.assertEqual(result["exchange_mutations"], 0)

    async def test_market_reader_failure_fails_closed(self):
        position = SimpleNamespace(
            symbol="BTCUSDT", side="LONG", average_price="100",
            mark_price="101", unrealized_pnl="1",
        )
        positions_reader = AsyncMock(return_value=[position])
        market_reader = AsyncMock(side_effect=RuntimeError("unavailable"))
        result = await run_read_only_adaptive_position_audit(
            positions_reader=positions_reader,
            market_reader=market_reader,
        )
        self.assertEqual(result["hold"], 1)
        self.assertEqual(result["exchange_mutations"], 0)
        self.assertEqual(result["results"][0]["reason"], "market_data_stale_or_unavailable")


if __name__ == "__main__":
    unittest.main()
