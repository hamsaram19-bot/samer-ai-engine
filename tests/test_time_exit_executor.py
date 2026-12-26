from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from app.time_exit_executor import ToobitTimeExitExecutor
from app.time_exit_ledger import SQLiteTimeExitLedger

NOW = 1_800_000_000_000
CANDIDATE = {
    "status": "MAPPED", "trade_history_verified": True, "lifecycle_verified": True,
    "symbol": "BTC-SWAP-USDT", "position_side": "LONG",
    "position_key": "entry-123", "entry_exchange_order_id": "123",
    "first_open_time_ms": NOW - 6 * 60 * 60 * 1000,
    "exchange_contracts": "2", "available_contracts": "2",
    "protection": {"stop_loss_order_id": "501", "take_profit_order_id": "502"},
}


class FakeToobit:
    def __init__(self, *, final_position="0", submitted_status="FILLED", executed="2"):
        self.position = "2"
        self.final_position = final_position
        self.submitted_status = submitted_status
        self.executed = executed
        self.cancelled = []
        self.closed = []
        self.algos = [
            {"symbol": "BTC-SWAP-USDT", "positionSide": "LONG", "status": "ORDER_NEW", "orderId": "501",
             "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP", "stopPrice": "90", "triggerBy": "CONTRACT_PRICE", "origQty": "2"},
            {"symbol": "BTC-SWAP-USDT", "positionSide": "LONG", "status": "ORDER_NEW", "orderId": "502",
             "stopOrderType": "TAKE_PROFIT", "stopType": "FIXED_STOP", "stopPrice": "120", "triggerBy": "MARK_PRICE", "origQty": "2"},
        ]

    async def get_positions(self, *, symbol, side):
        return {"data": [{"symbol": symbol, "side": side, "position": self.position, "available": self.position}]}

    async def list_open_algo_orders(self, *, symbol):
        return {"data": list(self.algos)}

    async def create_close_order_v1(self, **kwargs):
        self.closed.append(kwargs)
        self.position = self.final_position
        return {"data": {"orderId": "9001", "status": self.submitted_status, "executedQty": self.executed}}

    async def cancel_close_order_v1(self, **kwargs):
        self.cancelled.append(kwargs)
        return {"data": {"status": "CANCELED"}}

    async def get_close_order_v1(self, **kwargs):
        return {"data": {"orderId": "9001", "status": "CANCELED", "executedQty": self.executed}}


    async def list_open_tpsl_orders(self, *, symbol):
        return {"data": list(self.algos if hasattr(self, 'algos') else self.active_algo)}

    async def set_trading_stop(self, *, symbol, side, stop_loss, take_profit, sl_trigger_by, tp_trigger_by, sl_size, tp_size):
        self.resize_calls = getattr(self, "resize_calls", [])
        self.resize_calls.append({"symbol": symbol, "side": side, "sl_size": sl_size, "tp_size": tp_size})
        bad = getattr(self, "bad_resize_readback", False)
        self.algos = [
            {"symbol": symbol, "positionSide": side, "status": "ORDER_NEW", "orderId": "601", "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP", "stopPrice": stop_loss, "triggerBy": sl_trigger_by, "origQty": "9" if bad else sl_size},
            {"symbol": symbol, "positionSide": side, "status": "ORDER_NEW", "orderId": "602", "stopOrderType": "TAKE_PROFIT", "stopType": "FIXED_STOP", "stopPrice": take_profit, "triggerBy": tp_trigger_by, "origQty": tp_size},
        ]
        return {"code": 200, "data": {"success": True}}

    async def cancel_algo_order_v2(self, *, order_id):
        self.algos = [row for row in self.algos if row["orderId"] != order_id]
        return {"data": {"orderId": order_id, "status": "CANCELED"}}


class TimeExitExecutorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "time-exit.sqlite3")

    async def asyncTearDown(self):
        self.temp_dir.cleanup()

    def make_ledger(self):
        return SQLiteTimeExitLedger(self.db_path)

    async def test_full_close_is_verified_only_after_flat_and_tpsl_cleanup(self):
        client, ledger = FakeToobit(), self.make_ledger()
        result = await ToobitTimeExitExecutor(client=client, ledger=ledger).execute(CANDIDATE, now_ms=NOW)
        self.assertEqual(result["state"], "VERIFIED")
        self.assertEqual(len(client.closed), 1)
        self.assertEqual({row["orderId"] for row in client.algos}, set())
        self.assertEqual(ledger.get("entry-123")["state"], "VERIFIED")

    async def test_partial_close_resizes_both_protection_legs_and_verifies_readback(self):
        client = FakeToobit(final_position="1", submitted_status="PARTIALLY_FILLED", executed="1")
        ledger = self.make_ledger()
        result = await ToobitTimeExitExecutor(client=client, ledger=ledger).execute(CANDIDATE, now_ms=NOW)
        self.assertEqual(result["state"], "PARTIAL_PROTECTION_VERIFIED")
        self.assertEqual(result["remaining_quantity"], "1")
        self.assertTrue(result["protection_coverage_verified"])
        self.assertEqual(client.resize_calls[0]["sl_size"], "1")
        self.assertEqual(client.resize_calls[0]["tp_size"], "1")
        saved = ledger.get("entry-123")
        self.assertEqual(saved["state"], "PARTIALLY_FILLED")
        self.assertIn('"stop_loss_order_id":"601"', saved["recovery_metadata_json"])
        self.assertIn('"take_profit_order_id":"602"', saved["recovery_metadata_json"])

    async def test_partial_close_with_bad_protection_readback_stays_recovery_required(self):
        client = FakeToobit(final_position="1", submitted_status="PARTIALLY_FILLED", executed="1")
        client.bad_resize_readback = True
        result = await ToobitTimeExitExecutor(client=client, ledger=self.make_ledger()).execute(CANDIDATE, now_ms=NOW)
        self.assertEqual(result["state"], "PARTIAL_RECOVERY_REQUIRED")
        self.assertFalse(result["protection_coverage_verified"])
        self.assertIn("remainder_protection_resize_unverified", result["reason"])

    async def test_unverified_ownership_never_submits(self):
        client = FakeToobit()
        candidate = {**CANDIDATE, "trade_history_verified": False}
        result = await ToobitTimeExitExecutor(client=client, ledger=self.make_ledger()).execute(candidate, now_ms=NOW)
        self.assertEqual(result["state"], "BLOCKED")
        self.assertFalse(client.closed)

    async def test_position_not_fully_available_never_submits(self):
        class LockedPosition(FakeToobit):
            async def get_positions(self, *, symbol, side):
                return {"data": [{"symbol": symbol, "side": side, "position": "2", "available": "1"}]}
        client = LockedPosition()
        with self.assertRaisesRegex(RuntimeError, "quantity_mismatch_or_not_fully_available"):
            await ToobitTimeExitExecutor(client=client, ledger=self.make_ledger()).execute(CANDIDATE, now_ms=NOW)
        self.assertFalse(client.closed)

    async def test_unknown_protection_order_blocks_close(self):
        client = FakeToobit()
        client.algos.append({"symbol": "BTC-SWAP-USDT", "positionSide": "LONG", "status": "ORDER_NEW", "orderId": "999"})
        with self.assertRaisesRegex(RuntimeError, "protection_set_not_exactly_verified"):
            await ToobitTimeExitExecutor(client=client, ledger=self.make_ledger()).execute(CANDIDATE, now_ms=NOW)
        self.assertFalse(client.closed)

    async def test_existing_intent_is_never_resubmitted(self):
        client, ledger = FakeToobit(), self.make_ledger()
        ledger.register_submission(
            position_key="entry-123", symbol="BTC-SWAP-USDT", position_side="LONG",
            entry_exchange_order_id="123", policy_version="samer-toobit-owned-time-exit-6h-v1",
            client_order_id="SAMER6Hexisting", requested_quantity="2",
        )
        result = await ToobitTimeExitExecutor(client=client, ledger=ledger).execute(CANDIDATE, now_ms=NOW)
        self.assertEqual(result["reason"], "existing_intent_no_resubmit")
        self.assertFalse(client.closed)
