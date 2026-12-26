from __future__ import annotations

import unittest

from app.time_exit_protection_cleanup import (
    TimeExitProtectionCleanupError, cancel_owned_protection_after_flat,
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


if __name__ == "__main__":
    unittest.main()
