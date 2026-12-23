"""Audit-level tests for which ledger entry may be mapped to a live position.

The real audit runs against a temporary SQLite ledger and a fake read-only
exchange client; nothing touches the network.
"""
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import sqlite3

from app import toobit_live_adapter as adapter
from app.order_ledger import SQLiteOrderLedger
from app.position_sync import FuturesPosition

SYMBOL = "BTC-SWAP-USDT"
NOW = datetime.now(timezone.utc)


def _ms(value):
    return int(value.timestamp() * 1000)


class _FakeReadOnlyClient:
    trades: list = []

    def __init__(self, *args, **kwargs):
        pass

    async def get_commission_rate(self, **kwargs):
        return {"data": {"closeTakerFee": "0.0006"}}

    async def aclose(self):
        return None


class AuditCandidateSelectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = str(Path(directory.name) / "samer.db")
        adapter._meta_db(self.database)
        SQLiteOrderLedger(self.database)
        self.trades = []

    def add_entry(self, name, order_id, *, snapshot_age=timedelta(days=1),
                  snapshot=True, state="FILLED", executed="2"):
        created = (NOW - snapshot_age).isoformat()
        with closing(sqlite3.connect(self.database)) as db:
            db.execute(
                "INSERT INTO samer_order_ledger VALUES (?, ?, 'BUY', 'LIMIT', '2', NULL, '2', ?, ?, ?, 0, ?, ?)",
                (name, SYMBOL, executed, state, order_id, created, created),
            )
            db.execute(
                """INSERT INTO samer_live_order_protection (
                    client_order_id, position_side, stop_price, trigger_by, close_side,
                    take_profit_price, created_at, stop_loss_order_id,
                    stop_loss_client_order_id, take_profit_order_id,
                    take_profit_client_order_id, protected_quantity,
                    pre_entry_position_contracts, pre_entry_opposite_position_contracts,
                    pre_entry_snapshot_at, initial_net_risk_estimate_usdt,
                    initial_order_quantity
                ) VALUES (?, 'LONG', '90', 'MARK_PRICE', 'SELL_CLOSE', '130', ?,
                          ?, ?, ?, ?, '2', ?, ?, ?, '1', '2')""",
                (name, created, f"{order_id}1", f"{name}-sl", f"{order_id}2", f"{name}-tp",
                 "0" if snapshot else None, "0" if snapshot else None,
                 created if snapshot else None),
            )
            db.commit()

    def add_trade(self, trade_id, order_id, side, age):
        self.trades.append({
            "id": str(trade_id), "orderId": str(order_id), "symbol": SYMBOL,
            "side": side, "time": _ms(NOW - age), "qty": "2", "price": "100",
            "commission": "0.01", "commissionAsset": "USDT", "realizedPnl": "0",
        })

    async def audit(self):
        position = FuturesPosition(
            symbol=SYMBOL, side="LONG", contracts=Decimal("2"),
            available_contracts=Decimal("2"), average_price=Decimal("100"),
            mark_price=Decimal("110"), unrealized_pnl=Decimal("20"),
            leverage=Decimal("5"), margin_type="CROSSED",
            realized_pnl=Decimal("0"),
            unrealized_pnl_reported=True, realized_pnl_reported=True,
        )

        async def trade_history(client, *, start_time_ms, end_time_ms, **kwargs):
            return [row for row in self.trades if start_time_ms <= row["time"] <= end_time_ms]

        filters = SimpleNamespace(
            tick_size=Decimal("0.1"), contract_multiplier=Decimal("1"),
            quantity_precision=Decimal("1"), step_size_underlying=Decimal("1"),
            min_qty_underlying=Decimal("1"), max_qty_underlying=Decimal("1000"),
        )
        with (
            patch.object(adapter, "_db_path", return_value=self.database),
            patch.object(adapter, "_credentials", return_value=("key", "secret")),
            patch.object(adapter, "get_live_open_positions_readonly",
                         new=AsyncMock(return_value=(position,))),
            patch.object(adapter, "ToobitV2OrderClient", _FakeReadOnlyClient),
            patch.object(adapter, "_contract_filters", new=AsyncMock(return_value=filters)),
            patch.object(adapter, "_fetch_complete_user_trade_history", new=trade_history),
            patch.object(adapter, "_fetch_complete_funding_settlements",
                         new=AsyncMock(return_value=[])),
        ):
            report = await adapter._build_staged_profit_lifecycle_audit(adapter.Response())
        self.assertFalse(report["live_order_submission"])
        return report["results"][0]

    async def test_legacy_row_plus_valid_entry_maps_the_valid_entry(self):
        self.add_entry("legacy", "500", snapshot=False, snapshot_age=timedelta(days=5))
        self.add_entry("valid", "700")
        self.add_trade(1, "700", "BUY_OPEN", timedelta(hours=12))
        result = await self.audit()
        self.assertEqual(result["status"], "MAPPED", result.get("reason"))
        self.assertEqual(result["entry_client_order_id"], "valid")
        self.assertEqual(result["skipped_legacy_missing_snapshot_candidates"], 1)

    async def test_legacy_only_stays_unresolved(self):
        self.add_entry("legacy", "500", snapshot=False)
        result = await self.audit()
        self.assertEqual(result["status"], "UNRESOLVED")
        self.assertEqual(result["reason"], "entry_preflight_position_snapshot_missing")

    async def test_skipped_legacy_owner_cannot_be_replaced_by_another_entry(self):
        self.add_entry("legacy", "500", snapshot=False)
        self.add_entry("valid", "700", snapshot_age=timedelta(days=2))
        # The valid entry opened and closed; the legacy order opened what is live.
        self.add_trade(1, "700", "BUY_OPEN", timedelta(hours=30))
        self.add_trade(2, "7001", "SELL_CLOSE", timedelta(hours=29))
        self.add_trade(3, "500", "BUY_OPEN", timedelta(hours=12))
        result = await self.audit()
        self.assertEqual(result["status"], "UNRESOLVED")
        self.assertEqual(result["reason"], "entry_preflight_position_snapshot_missing")

    async def test_entry_older_than_window_does_not_block_newer_valid_entry(self):
        # A non-terminal state would need an exchange lookup if not skipped first.
        self.add_entry("old", "500", snapshot_age=timedelta(days=120), state="ACKNOWLEDGED")
        self.add_entry("valid", "700")
        self.add_trade(1, "700", "BUY_OPEN", timedelta(hours=12))
        result = await self.audit()
        self.assertEqual(result["status"], "MAPPED", result.get("reason"))
        self.assertEqual(result["entry_client_order_id"], "valid")
        self.assertEqual(result["skipped_outside_history_window_candidates"], 1)
        self.assertEqual(result["skipped_legacy_missing_snapshot_candidates"], 0)

    async def test_only_old_entry_stays_unresolved(self):
        self.add_entry("old", "500", snapshot_age=timedelta(days=120))
        result = await self.audit()
        self.assertEqual(result["status"], "UNRESOLVED")
        self.assertEqual(result["reason"], "entry_trade_history_outside_complete_90_day_window")

    async def test_terminal_unfilled_legacy_rows_do_not_report_missing_snapshot(self):
        for index, state in enumerate(("REJECTED", "CANCELLED", "CANCELED", "EXPIRED")):
            self.add_entry(f"legacy-{state}", str(500 + index), snapshot=False,
                           state=state, executed="0")
        result = await self.audit()
        self.assertEqual(result["status"], "UNRESOLVED")
        self.assertEqual(result["reason"], "exchange_position_has_no_exact_bot_lifecycle_match")
        self.assertEqual(result["skipped_legacy_missing_snapshot_candidates"], 0)

    async def test_terminal_legacy_row_with_a_fill_is_still_counted(self):
        self.add_entry("legacy", "500", snapshot=False, state="CANCELED", executed="1")
        result = await self.audit()
        self.assertEqual(result["reason"], "entry_preflight_position_snapshot_missing")


if __name__ == "__main__":
    unittest.main()
