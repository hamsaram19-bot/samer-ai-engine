from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, patch

from app import main


class AdaptiveAuditRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_authenticated_route_uses_futures_mark_price_candles_and_stays_read_only(self):
        candles = [{"time": 1, "open": 1, "high": 2, "low": 1, "close": 2, "volume": 1}]
        snapshot = {"candles": candles, "atr": "1", "read_only": True}
        audit = {
            "mode": "READ_ONLY_ADAPTIVE_AUDIT",
            "positions": 0,
            "hold": 0,
            "update_protection_candidates": 0,
            "close_and_reevaluate_candidates": 0,
            "exchange_mutations": 0,
            "results": [],
        }

        evidence = {
            tf: {"fast_ema": 2, "slow_ema": 1, "adx": 30, "volume_ratio": 1.2,
                 "closed_closes": [1, 2, 3], "age_seconds": 1}
            for tf in ("5m", "15m", "1h")
        }
        now_ms = int(main.datetime.now(main.timezone.utc).timestamp() * 1000)

        async def exercise_readers(**kwargs):
            self.assertEqual(await kwargs["positions_reader"](), [])
            self.assertEqual(await kwargs["protection_reader"](), {"results": []})
            market = await kwargs["market_reader"]("BTC-SWAP-USDT")
            self.assertEqual(market["candles"], candles)
            self.assertEqual(market["atr"], "1")
            self.assertEqual(market["reversal_timeframes"], evidence)
            self.assertAlmostEqual(market["spread_pct"], 0.02, places=10)
            self.assertAlmostEqual(market["funding_rate_pct"], 0.01, places=10)
            self.assertEqual(kwargs["interval_ms"], 900_000)
            return audit

        async def public_get(path):
            if "bookTicker" in path:
                return [{"s": "BTC-SWAP-USDT", "b": "99.99", "a": "100.01", "t": now_ms}]
            return [{"symbol": "BTC-SWAP-USDT", "rate": "0.0001"}]

        class FakeModeClient:
            async def get_account_leverage(self):
                return [{"symbolId": "BTC-SWAP-USDT", "positionMode": "ONE_WAY"}]

            async def aclose(self):
                return None

        with (
            patch.dict("os.environ", {
                "TOOBIT_LIVE_API_KEY": "test-key",
                "TOOBIT_LIVE_API_SECRET": "test-secret",
            }),
            patch.object(main, "ToobitV2OrderClient", return_value=FakeModeClient()) as mode_client,
            patch.object(main, "_require_internal_admin") as auth,
            patch.object(main, "fetch_closed_futures_mark_price_candles", new=AsyncMock(return_value=candles)) as fetch,
            patch.object(main, "fetch_closed_candles", new=AsyncMock(return_value=candles)) as trade_fetch,
            patch.object(main, "build_reversal_timeframe_evidence", return_value=evidence),
            patch.object(main, "toobit_get", new=AsyncMock(side_effect=public_get)) as public_data,
            patch.object(main, "build_adaptive_market_snapshot", return_value=snapshot) as build,
            patch.object(main, "run_read_only_adaptive_position_audit", new=AsyncMock(side_effect=exercise_readers)) as run_audit,
            patch.object(main, "get_live_open_positions_readonly", new=AsyncMock(return_value=[])) as positions,
            patch.object(main, "audit_live_position_protection", new=AsyncMock(return_value={"results": []})) as protection,
        ):
            result = await main.toobit_adaptive_position_audit_readonly("Bearer test-token")

        auth.assert_called_once_with("Bearer test-token")
        fetch.assert_awaited_once_with("BTC-SWAP-USDT", "15m", limit=100)
        self.assertEqual(trade_fetch.await_count, 3)
        self.assertEqual(public_data.await_count, 2)
        build.assert_called_once()
        self.assertEqual(result["account_mode"]["mode"], "ONE_WAY")
        self.assertEqual(result["account_mode"]["status"], "CONFIRMED")
        mode_client.assert_called_once_with("test-key", "test-secret", mutations_enabled=False)
        self.assertEqual(result["endpoint_mode"], "READ_ONLY")
        self.assertEqual(result["exchange_mutations"], 0)
        self.assertFalse(result["live_order_submission"])
        run_audit.assert_awaited_once()
        positions.assert_awaited_once()
        protection.assert_awaited_once_with(authorization="Bearer test-token")

    async def test_auth_failure_stops_before_exchange_or_market_reads(self):
        with (
            patch.object(main, "_require_internal_admin", side_effect=main.HTTPException(status_code=401)),
            patch.object(main, "fetch_closed_futures_mark_price_candles", new=AsyncMock()) as fetch,
            patch.object(main, "run_read_only_adaptive_position_audit", new=AsyncMock()) as run_audit,
        ):
            with self.assertRaises(main.HTTPException):
                await main.toobit_adaptive_position_audit_readonly("invalid")
        fetch.assert_not_awaited()
        run_audit.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
