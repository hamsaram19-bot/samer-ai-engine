from __future__ import annotations

import unittest
import tempfile
from pathlib import Path

from app.time_exit_ledger import SQLiteTimeExitLedger
from app.time_exit_worker import (
    TimeExitWorkerError, run_owned_time_exit_cycle, recover_pending_time_exit_intents,
)


class FakeExecutor:
    def __init__(self):
        self.calls = []

    async def execute(self, candidate, *, now_ms):
        self.calls.append((candidate, now_ms))
        return {"state": "VERIFIED", "client_order_id": "SAMER6Htest"}


class TimeExitWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_completed_verified_mapped_candidates_reach_executor(self):
        executor = FakeExecutor()

        async def audit():
            return {
                "status": "completed",
                "results": [
                    {
                        "status": "MAPPED", "position_key": "owned-1",
                        "trade_history_verified": True, "lifecycle_verified": True,
                        "available_quantity_matches": True,
                    },
                    {
                        "status": "MAPPED", "position_key": "unknown-2",
                        "trade_history_verified": False, "lifecycle_verified": True,
                        "available_quantity_matches": True,
                    },
                    {"status": "UNRESOLVED", "position_key": "manual-3"},
                ],
            }

        result = await run_owned_time_exit_cycle(
            audit_provider=audit, executor=executor, now_ms=123456,
        )
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(executor.calls[0][0]["position_key"], "owned-1")
        self.assertEqual(executor.calls[0][1], 123456)
        self.assertEqual(result["mapped_candidates"], 2)
        self.assertEqual(result["outcomes"][1]["state"], "BLOCKED")

    async def test_incomplete_audit_fails_closed_before_executor(self):
        executor = FakeExecutor()

        async def audit():
            return {"status": "unavailable", "results": []}

        with self.assertRaisesRegex(TimeExitWorkerError, "audit_not_completed"):
            await run_owned_time_exit_cycle(audit_provider=audit, executor=executor, now_ms=1)
        self.assertEqual(executor.calls, [])

    async def test_malformed_audit_results_fail_closed(self):
        executor = FakeExecutor()

        async def audit():
            return {"status": "completed", "results": {"not": "a list"}}

        with self.assertRaisesRegex(TimeExitWorkerError, "results_invalid"):
            await run_owned_time_exit_cycle(audit_provider=audit, executor=executor, now_ms=1)
        self.assertEqual(executor.calls, [])


class FakeRecoveryClient:
    def __init__(self, *, order_status="FILLED", executed="2", position="0", available="0"):
        self.order_status = order_status
        self.executed = executed
        self.position = position
        self.available = available
        self.active_algo = [
            {"symbol": "BTC-SWAP-USDT", "positionSide": "LONG", "status": "ORDER_NEW", "orderId": "sl-1", "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP", "stopPrice": "90", "triggerBy": "CONTRACT_PRICE", "origQty": "2"},
            {"symbol": "BTC-SWAP-USDT", "positionSide": "LONG", "status": "ORDER_NEW", "orderId": "tp-1", "stopOrderType": "TAKE_PROFIT", "stopType": "FIXED_STOP", "stopPrice": "120", "triggerBy": "MARK_PRICE", "origQty": "2"},
        ]
        self.canceled = []
        self.lose_resize_ack = False
        self.resize_calls = 0

    async def get_close_order_v1(self, *, symbol, orig_client_order_id):
        return {"data": {
            "symbol": symbol, "clientOrderId": orig_client_order_id,
            "status": self.order_status, "executedQty": self.executed,
            "orderId": "close-1",
        }}

    async def get_positions(self, *, symbol, side):
        if self.position == "0":
            return {"data": []}
        return {"data": [{
            "symbol": symbol, "side": side,
            "position": self.position, "available": self.available,
        }]}

    async def list_open_algo_orders(self, *, symbol):
        return {"data": list(self.active_algo)}


    async def list_open_tpsl_orders(self, *, symbol):
        return {"data": list(self.algos if hasattr(self, 'algos') else self.active_algo)}

    async def set_trading_stop(self, *, symbol, side, stop_loss, take_profit,
                               sl_trigger_by, tp_trigger_by, sl_size, tp_size):
        self.resize_calls += 1
        self.active_algo = [
            {"symbol": symbol, "positionSide": side, "status": "ORDER_NEW", "orderId": "sl-new",
             "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP", "stopPrice": stop_loss,
             "triggerBy": sl_trigger_by, "origQty": sl_size},
            {"symbol": symbol, "positionSide": side, "status": "ORDER_NEW", "orderId": "tp-new",
             "stopOrderType": "TAKE_PROFIT", "stopType": "FIXED_STOP", "stopPrice": take_profit,
             "triggerBy": tp_trigger_by, "origQty": tp_size},
        ]
        if self.lose_resize_ack:
            self.lose_resize_ack = False
            raise TimeoutError("resize_applied_ack_lost")
        return {"code": 200, "data": {"success": True}}

    async def cancel_algo_order_v2(self, *, order_id):
        self.canceled.append(order_id)
        self.active_algo = [row for row in self.active_algo if row["orderId"] != order_id]
        return {"data": {"orderId": order_id, "status": "ORDER_CANCELED"}}


class TimeExitRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ledger = SQLiteTimeExitLedger(str(Path(self.temp.name) / "samer.db"))
        self.intent = self.ledger.register_submission(
            position_key="owned-btc-long",
            symbol="BTC-SWAP-USDT",
            position_side="LONG",
            entry_exchange_order_id="entry-1",
            policy_version="SAMER_6H_V1",
            client_order_id="SAMER6Hrestart001",
            requested_quantity="2",
            recovery_metadata={
                "status": "MAPPED",
                "trade_history_verified": True,
                "lifecycle_verified": True,
                "protection": {
                    "stop_loss_order_id": "sl-1",
                    "take_profit_order_id": "tp-1",
                    "stop_loss_price": "90",
                    "take_profit_price": "120",
                    "sl_trigger_by": "CONTRACT_PRICE",
                    "tp_trigger_by": "MARK_PRICE",
                },
            },
        )

    def tearDown(self):
        self.temp.cleanup()

    async def test_restart_recovery_verifies_filled_flat_and_cleans_only_saved_protection(self):
        client = FakeRecoveryClient()
        result = await recover_pending_time_exit_intents(client=client, ledger=self.ledger)
        self.assertEqual(result["verified"], 1)
        self.assertEqual(self.ledger.get("owned-btc-long")["state"], "VERIFIED")
        self.assertEqual(set(client.canceled), {"sl-1", "tp-1"})
        self.assertEqual(result["close_order_resubmissions"], 0)

    async def test_partial_fill_after_restart_resizes_and_verifies_both_protection_legs(self):
        client = FakeRecoveryClient(order_status="CANCELED", executed="1", position="1", available="1")
        result = await recover_pending_time_exit_intents(client=client, ledger=self.ledger)
        self.assertEqual(result["outcomes"][0]["state"], "PARTIAL_PROTECTION_VERIFIED")
        self.assertTrue(result["outcomes"][0]["protection_coverage_verified"])
        self.assertEqual(self.ledger.get("owned-btc-long")["state"], "PARTIALLY_FILLED")
        saved = self.ledger.get("owned-btc-long")["recovery_metadata_json"]
        self.assertIn('"stop_loss_order_id":"sl-new"', saved)
        self.assertIn('"take_profit_order_id":"tp-new"', saved)
        self.assertEqual(result["close_order_resubmissions"], 0)


    async def test_restart_recovers_lost_resize_ack_by_exact_saved_geometry_without_second_mutation(self):
        client = FakeRecoveryClient(order_status="CANCELED", executed="1", position="1", available="1")
        client.lose_resize_ack = True
        first = await recover_pending_time_exit_intents(client=client, ledger=self.ledger)
        self.assertEqual(first["outcomes"][0]["state"], "PARTIAL_RECOVERY_REQUIRED")
        self.assertEqual(client.resize_calls, 1)
        second = await recover_pending_time_exit_intents(client=client, ledger=self.ledger)
        self.assertEqual(second["outcomes"][0]["state"], "PARTIAL_PROTECTION_VERIFIED")
        self.assertEqual(client.resize_calls, 1)
        saved = self.ledger.get("owned-btc-long")["recovery_metadata_json"]
        self.assertIn('"stop_loss_order_id":"sl-new"', saved)
        self.assertIn('"take_profit_order_id":"tp-new"', saved)

    async def test_flat_position_without_full_fill_keeps_protection(self):
        client = FakeRecoveryClient(order_status="CANCELED", executed="1", position="0", available="0")
        result = await recover_pending_time_exit_intents(client=client, ledger=self.ledger)
        self.assertEqual(result["outcomes"][0]["state"], "FLAT_BUT_CLOSE_FILL_UNPROVEN")
        self.assertEqual(client.canceled, [])
        self.assertNotEqual(self.ledger.get("owned-btc-long")["state"], "VERIFIED")
