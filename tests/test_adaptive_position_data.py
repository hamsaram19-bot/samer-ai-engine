from __future__ import annotations

import unittest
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

    def _position(self):
        return {
            "symbol": "BTC-SWAP-USDT", "side": "LONG",
            "average_price": "100", "mark_price": "130",
            "unrealized_pnl": "30", "contracts": "2",
            "available_contracts": "2",
        }

    def _protection(self):
        return {"results": [{
            "symbol": "BTC-SWAP-USDT", "side": "LONG",
            "contracts": "2", "available_contracts": "2",
            "status": "FULLY_PROTECTED", "stop_loss_active": True,
            "take_profit_active": True, "stop_loss_full_coverage_count": 1,
            "take_profit_full_coverage_count": 1,
            "stop_loss_price": "120", "take_profit_price": "150",
        }]}

    async def test_reads_three_snapshots_without_mutation(self):
        now_ms = 1_800_000_000_000
        positions_reader = AsyncMock(return_value={"positions": [self._position()]})
        protection_reader = AsyncMock(return_value=self._protection())
        market_reader = AsyncMock(return_value={
            "candles": self._candles(now_ms), "atr": "2",
            "reversal_timeframes": {"5m": {"age_seconds": 1}, "15m": {"age_seconds": 2}, "1h": {"age_seconds": 3}},
            "spread_pct": "0.02", "funding_rate_pct": "0.01",
        })
        with patch("app.adaptive_position_data.time.time", return_value=now_ms / 1000):
            result = await run_read_only_adaptive_position_audit(
                positions_reader=positions_reader,
                protection_reader=protection_reader,
                market_reader=market_reader,
            )
        positions_reader.assert_awaited_once()
        protection_reader.assert_awaited_once()
        market_reader.assert_awaited_once_with("BTC-SWAP-USDT")
        self.assertEqual(result["mode"], "READ_ONLY_ADAPTIVE_AUDIT")
        self.assertEqual(result["exchange_mutations"], 0)

    async def test_mapping_position_and_verified_protection_are_joined(self):
        now_ms = 1_800_000_000_000
        positions_reader = AsyncMock(return_value=[self._position()])
        protection_reader = AsyncMock(return_value=self._protection())
        market_reader = AsyncMock(return_value={
            "candles": self._candles(now_ms), "atr": "2",
        })
        with patch("app.adaptive_position_data.time.time", return_value=now_ms / 1000):
            result = await run_read_only_adaptive_position_audit(
                positions_reader=positions_reader,
                protection_reader=protection_reader,
                market_reader=market_reader,
            )
        self.assertEqual(result["positions"], 1)
        self.assertEqual(result["exchange_mutations"], 0)

    async def test_missing_exchange_verified_protection_fails_closed(self):
        positions_reader = AsyncMock(return_value=[self._position()])
        protection_reader = AsyncMock(return_value={"results": []})
        market_reader = AsyncMock()
        result = await run_read_only_adaptive_position_audit(
            positions_reader=positions_reader,
            protection_reader=protection_reader,
            market_reader=market_reader,
        )
        self.assertEqual(result["hold"], 1)
        self.assertEqual(result["results"][0]["reason"], "both_exchange_protection_legs_not_verified")
        market_reader.assert_not_awaited()
        self.assertEqual(result["exchange_mutations"], 0)

    async def test_partial_available_quantity_fails_closed(self):
        position = {**self._position(), "available_contracts": "1"}
        result = await run_read_only_adaptive_position_audit(
            positions_reader=AsyncMock(return_value=[position]),
            protection_reader=AsyncMock(return_value=self._protection()),
            market_reader=AsyncMock(),
        )
        self.assertEqual(result["results"][0]["reason"], "position_quantity_unverified")
        self.assertEqual(result["exchange_mutations"], 0)


    async def test_stale_protection_quantity_mismatch_fails_closed(self):
        stale_protection = self._protection()
        stale_protection["results"][0]["contracts"] = "3"
        market_reader = AsyncMock()
        result = await run_read_only_adaptive_position_audit(
            positions_reader=AsyncMock(return_value=[self._position()]),
            protection_reader=AsyncMock(return_value=stale_protection),
            market_reader=market_reader,
        )
        self.assertEqual(result["hold"], 1)
        self.assertEqual(result["results"][0]["reason"], "both_exchange_protection_legs_not_verified")
        market_reader.assert_not_awaited()
        self.assertEqual(result["exchange_mutations"], 0)

    async def test_market_reader_failure_fails_closed(self):
        result = await run_read_only_adaptive_position_audit(
            positions_reader=AsyncMock(return_value=[self._position()]),
            protection_reader=AsyncMock(return_value=self._protection()),
            market_reader=AsyncMock(side_effect=RuntimeError("unavailable")),
        )
        self.assertEqual(result["hold"], 1)
        self.assertEqual(result["exchange_mutations"], 0)
        self.assertEqual(result["results"][0]["reason"], "market_data_stale_or_unavailable")


if __name__ == "__main__":
    unittest.main()
