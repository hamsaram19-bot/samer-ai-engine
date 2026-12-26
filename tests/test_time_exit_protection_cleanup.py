from __future__ import annotations

import unittest

from app.time_exit_protection_cleanup import (
    TimeExitProtectionCleanupError, cancel_owned_protection_after_flat,
    resize_owned_protection_for_remainder,
)


class FakeClient:
    def __init__(self, *, position="0", available="0", rows=None, fail_cancel=False, empty_positions=False):
        self.position = position
        self.available = available
        self.rows = list(rows or [])
        self.fail_cancel = fail_cancel
        self.empty_positions = empty_positions
        self.canceled = []

    async def get_positions(self, *, symbol, side):
        if self.empty_positions:
            return {"data": []}
        return {"data": [{
            "symbol": symbol, "side": side,
            "position": self.position, "available": self.available,
        }]}

    async def list_open_algo_orders(self, *, symbol):
        return {"data": [dict(row) for row in self.rows]}

    async def cancel_algo_order_v2(self, *, order_id):
        if self.fail_cancel:
            raise RuntimeError("cancel_unknown")
        self.canceled.append(order_id)
        self.rows = [row for row in self.rows if row["orderId"] != order_id]
        return {"data": {"orderId": order_id, "status": "ORDER_CANCELED"}}


class TimeExitProtectionCleanupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.candidate = {
            "status": "MAPPED",
            "trade_history_verified": True,
            "lifecycle_verified": True,
            "position_key": "toobit-entry:entry-1:order-1",
            "symbol": "BTC-SWAP-USDT",
            "position_side": "LONG",
            "protection": {
                "stop_loss_order_id": "101",
                "take_profit_order_id": "102",
            },
        }
        self.rows = [
            {"orderId": "101", "symbol": "BTC-SWAP-USDT", "positionSide": "LONG", "status": "ORDER_NEW"},
            {"orderId": "102", "symbol": "BTC-SWAP-USDT", "positionSide": "LONG", "status": "ORDER_NEW"},
        ]

    async def test_cancels_only_exact_owned_orders_after_flat_and_verifies(self):
        client = FakeClient(rows=self.rows)
        result = await cancel_owned_protection_after_flat(client=client, candidate=self.candidate)
        self.assertEqual(result["status"], "PROTECTION_CLEANUP_VERIFIED")
        self.assertEqual(set(client.canceled), {"101", "102"})
        self.assertEqual(result["active_protection_orders_remaining"], 0)

    async def test_empty_symbol_scoped_position_snapshot_is_flat(self):
        client = FakeClient(rows=self.rows, empty_positions=True)
        result = await cancel_owned_protection_after_flat(client=client, candidate=self.candidate)
        self.assertEqual(result["status"], "PROTECTION_CLEANUP_VERIFIED")
        self.assertEqual(set(client.canceled), {"101", "102"})

    async def test_nonflat_position_is_never_used_to_cancel_protection(self):
        client = FakeClient(position="0.01", rows=self.rows)
        with self.assertRaisesRegex(TimeExitProtectionCleanupError, "position_not_flat"):
            await cancel_owned_protection_after_flat(client=client, candidate=self.candidate)
        self.assertEqual(client.canceled, [])

    async def test_unverified_or_manual_position_is_rejected(self):
        candidate = dict(self.candidate, lifecycle_verified=False)
        client = FakeClient(rows=self.rows)
        with self.assertRaisesRegex(TimeExitProtectionCleanupError, "ownership_unverified"):
            await cancel_owned_protection_after_flat(client=client, candidate=candidate)
        self.assertEqual(client.canceled, [])

    async def test_unknown_active_algo_order_blocks_all_cancellation(self):
        rows = self.rows + [{
            "orderId": "manual-999", "symbol": "BTC-SWAP-USDT",
            "positionSide": "LONG", "status": "ORDER_NEW",
        }]
        client = FakeClient(rows=rows)
        with self.assertRaisesRegex(TimeExitProtectionCleanupError, "unrecognized_active_algo"):
            await cancel_owned_protection_after_flat(client=client, candidate=self.candidate)
        self.assertEqual(client.canceled, [])

    async def test_cancel_failure_remains_unverified(self):
        client = FakeClient(rows=self.rows, fail_cancel=True)
        with self.assertRaisesRegex(RuntimeError, "cancel_unknown"):
            await cancel_owned_protection_after_flat(client=client, candidate=self.candidate)

    async def test_missing_protection_identity_is_rejected(self):
        candidate = dict(self.candidate)
        candidate["protection"] = {"stop_loss_order_id": "101"}
        client = FakeClient(rows=self.rows)
        with self.assertRaisesRegex(TimeExitProtectionCleanupError, "saved_protection_order_ids_invalid"):
            await cancel_owned_protection_after_flat(client=client, candidate=candidate)
        self.assertEqual(client.canceled, [])


class FakeResizeClient:
    def __init__(self):
        self.position = "1"
        self.available = "1"
        self.resize_calls = 0
        self.rows = [
            {"orderId": "101", "symbol": "BTC-SWAP-USDT", "positionSide": "LONG",
             "status": "ORDER_NEW", "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
             "stopPrice": "90", "triggerBy": "MARK_PRICE", "origQty": "2"},
            {"orderId": "102", "symbol": "BTC-SWAP-USDT", "positionSide": "LONG",
             "status": "ORDER_NEW", "stopOrderType": "TAKE_PROFIT", "stopType": "FIXED_STOP",
             "stopPrice": "110", "triggerBy": "CONTRACT_PRICE", "origQty": "2"},
        ]

    async def get_positions(self, *, symbol, side):
        return {"data": [{"symbol": symbol, "side": side,
                          "position": self.position, "available": self.available}]}

    async def list_open_tpsl_orders(self, *, symbol):
        return {"data": [dict(row) for row in self.rows]}

    async def set_trading_stop(self, *, symbol, side, stop_loss, take_profit,
                               sl_trigger_by, tp_trigger_by, sl_size, tp_size):
        self.resize_calls += 1
        self.rows = [
            {"orderId": "201", "symbol": symbol, "positionSide": side,
             "status": "ORDER_NEW", "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
             "stopPrice": stop_loss, "triggerBy": sl_trigger_by, "origQty": sl_size},
            {"orderId": "202", "symbol": symbol, "positionSide": side,
             "status": "ORDER_NEW", "stopOrderType": "TAKE_PROFIT", "stopType": "FIXED_STOP",
             "stopPrice": take_profit, "triggerBy": tp_trigger_by, "origQty": tp_size},
        ]
        raise TimeoutError("acknowledgement_lost_after_exchange_applied_resize")


class TimeExitProtectionResizeRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.candidate = {
            "status": "MAPPED", "trade_history_verified": True, "lifecycle_verified": True,
            "symbol": "BTC-SWAP-USDT", "position_side": "LONG",
            "protection": {
                "stop_loss_order_id": "101", "take_profit_order_id": "102",
                "stop_loss_price": "90", "take_profit_price": "110",
                "sl_trigger_by": "MARK_PRICE", "tp_trigger_by": "CONTRACT_PRICE",
            },
        }

    async def test_lost_resize_ack_is_recovered_by_exact_replacement_readback_without_resubmit(self):
        client = FakeResizeClient()
        with self.assertRaisesRegex(TimeoutError, "acknowledgement_lost"):
            await resize_owned_protection_for_remainder(
                client=client, candidate=self.candidate, remaining_quantity="1",
            )
        result = await resize_owned_protection_for_remainder(
            client=client, candidate=self.candidate, remaining_quantity="1",
        )
        self.assertEqual(result["status"], "REMAINDER_PROTECTION_VERIFIED")
        self.assertTrue(result["recovered_existing_resize"])
        self.assertEqual(result["stop_loss_order_id"], "201")
        self.assertEqual(result["take_profit_order_id"], "202")
        self.assertEqual(client.resize_calls, 1)

    async def test_changed_protection_ids_with_wrong_remaining_size_are_not_adopted(self):
        client = FakeResizeClient()
        client.rows[0]["orderId"] = "201"
        client.rows[1]["orderId"] = "202"
        with self.assertRaisesRegex(TimeExitProtectionCleanupError, "saved_protection_identity_mismatch"):
            await resize_owned_protection_for_remainder(
                client=client, candidate=self.candidate, remaining_quantity="1",
            )
        self.assertEqual(client.resize_calls, 0)


if __name__ == "__main__":
    unittest.main()
