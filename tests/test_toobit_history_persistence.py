import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import app.toobit_live_adapter as adapter


class _ReadOnlyFundingClient:
    def __init__(self, *args, **kwargs):
        if kwargs.get("mutations_enabled") is not False:
            raise AssertionError("funding client must remain read-only")

    async def aclose(self):
        return None


class ClosedHistoryPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_and_funding_are_durably_idempotent(self):
        now_ms = int(time.time() * 1000)
        closed = {
            "id": "position-closed", "symbol": "BTC-SWAP-USDT",
            "side": "LONG", "status": "CLOSED", "openTime": now_ms - 200_000,
            "closeTime": now_ms - 100_000, "openAvgPrice": "100",
            "closeAvgPrice": "101", "position": "2", "closeTotalQty": "2",
            "leverage": "3", "realizedPnL": "1.8",
            "realizedPnlWithoutFee": "2", "openFee": "0.1",
            "closeFee": "0.1", "unrealizedPnL": "0",
        }
        partial = {
            "id": "position-partial", "symbol": "ETH-SWAP-USDT",
            "side": "SHORT", "status": "PARTIAL_CLOSE", "openTime": now_ms - 200_000,
            "closeTime": now_ms - 40_000, "openAvgPrice": "2000",
            "closeAvgPrice": "1990", "position": "1", "closeTotalQty": "0.5",
            "leverage": "2", "realizedPnL": "0.4",
            "realizedPnlWithoutFee": "0.5", "openFee": "0.05",
            "closeFee": "0.05", "unrealizedPnL": "0.2",
        }
        funding = {
            "id": "99001", "symbol": "BTC-SWAP-USDT", "coin": "USDT",
            "flowType": "FUNDING_SETTLEMENT", "change": "-0.03",
            "created": str(now_ms - 50_000),
        }

        async def funding_for_symbol(client, *, target_symbol, **kwargs):
            return [funding] if target_symbol == "BTC-SWAP-USDT" else []

        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "samer.db")
            with (
                patch.object(adapter, "_authorize"),
                patch.object(adapter, "_credentials", return_value=("key", "secret")),
                patch.object(adapter, "_db_path", return_value=database),
                patch.object(adapter, "_fetch_history_positions_range",
                             new=AsyncMock(return_value=[closed, partial])),
                patch.object(adapter, "_positions",
                             new=AsyncMock(return_value=[SimpleNamespace(symbol="BTC-SWAP-USDT")])),
                patch.object(adapter, "ToobitV2OrderClient", _ReadOnlyFundingClient),
                patch.object(adapter, "_fetch_complete_funding_settlements",
                             new=AsyncMock(side_effect=funding_for_symbol)),
            ):
                first = await adapter.read_live_toobit_reports(
                    adapter.Response(), days=1, limit=500, authorization="test"
                )
                second = await adapter.read_live_toobit_reports(
                    adapter.Response(), days=1, limit=500, authorization="test"
                )

            self.assertEqual(first["returned_closed_positions"], 1)
            self.assertEqual(first["returned_partial_close_positions"], 1)
            self.assertEqual(first["funding_flow_count"], 1)
            self.assertTrue(first["funding_fetch_complete"])
            self.assertEqual(second["funding_flow_count"], 1)

            with sqlite3.connect(database) as db:
                history_count = db.execute(
                    "SELECT COUNT(*) FROM samer_closed_trade_history"
                ).fetchone()[0]
                funding_count = db.execute(
                    "SELECT COUNT(*) FROM samer_funding_flow_ledger"
                ).fetchone()[0]
                funding_status = db.execute(
                    "SELECT attribution_status FROM samer_funding_flow_ledger "
                    "WHERE exchange_flow_id='99001'"
                ).fetchone()[0]

            self.assertEqual(history_count, 2)
            self.assertEqual(funding_count, 1)
            self.assertEqual(funding_status, "SYMBOL_LEVEL_UNATTRIBUTED")


if __name__ == "__main__":
    unittest.main()
