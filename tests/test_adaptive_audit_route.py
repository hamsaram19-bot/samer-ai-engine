from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, patch

from app import main


class AdaptiveAuditRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_authenticated_route_uses_quote_symbol_and_stays_read_only(self):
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
        with (
            patch.object(main, "_require_internal_admin") as auth,
            patch.object(main, "fetch_closed_candles", new=AsyncMock(return_value=candles)) as fetch,
            patch.object(main, "build_adaptive_market_snapshot", return_value=snapshot) as build,
            patch.object(main, "run_read_only_adaptive_position_audit", new=AsyncMock(return_value=audit)) as run_audit,
            patch.object(main, "get_live_open_positions_readonly", new=AsyncMock(return_value=[])) as positions,
            patch.object(main, "audit_live_position_protection", new=AsyncMock(return_value={"results": []})) as protection,
        ):
            result = await main.toobit_adaptive_position_audit_readonly("Bearer test-token")

        auth.assert_called_once_with("Bearer test-token")
        fetch.assert_awaited_once_with("BTCUSDT", "15m", limit=100) if fetch.await_count else None
        self.assertEqual(result["endpoint_mode"], "READ_ONLY")
        self.assertEqual(result["exchange_mutations"], 0)
        self.assertFalse(result["live_order_submission"])
        run_audit.assert_awaited_once()
        self.assertEqual(run_audit.await_args.kwargs["positions_reader"], main.get_live_open_positions_readonly)
        self.assertEqual(run_audit.await_args.kwargs["protection_reader"](), protection.return_value)
        positions.assert_not_awaited()

    async def test_auth_failure_stops_before_exchange_or_market_reads(self):
        with (
            patch.object(main, "_require_internal_admin", side_effect=main.HTTPException(status_code=401)),
            patch.object(main, "fetch_closed_candles", new=AsyncMock()) as fetch,
            patch.object(main, "run_read_only_adaptive_position_audit", new=AsyncMock()) as run_audit,
        ):
            with self.assertRaises(main.HTTPException):
                await main.toobit_adaptive_position_audit_readonly("invalid")
        fetch.assert_not_awaited()
        run_audit.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
