from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.time_exit_ledger import SQLiteTimeExitLedger, TimeExitLedgerError


class TimeExitLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ledger = SQLiteTimeExitLedger(str(Path(self.temp.name) / "time-exit.sqlite"))
        self.intent = dict(
            position_key="toobit-entry:entry-1:order-1",
            symbol="BTC-SWAP-USDT",
            position_side="LONG",
            entry_exchange_order_id="order-1",
            policy_version="samer-toobit-owned-time-exit-6h-v1",
            client_order_id="samertimeexit001",
            requested_quantity="0.01",
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_claim_is_durable_and_idempotent(self):
        first = self.ledger.register_submission(**self.intent)
        self.assertTrue(first["submission_claimed"])
        reopened = SQLiteTimeExitLedger(self.ledger.database_path)
        second = reopened.register_submission(**self.intent)
        self.assertFalse(second["submission_claimed"])
        self.assertEqual(second["state"], "SUBMITTING")

    def test_recovery_metadata_survives_ledger_reopen(self):
        metadata = {
            "status": "MAPPED",
            "trade_history_verified": True,
            "lifecycle_verified": True,
            "protection": {
                "stop_loss_order_id": "123",
                "take_profit_order_id": "456",
            },
        }
        intent = dict(self.intent, recovery_metadata=metadata)
        self.ledger.register_submission(**intent)
        reopened = SQLiteTimeExitLedger(self.ledger.database_path)
        saved = reopened.get(self.intent["position_key"])
        self.assertEqual(saved["recovery_metadata_json"], '{"lifecycle_verified":true,"protection":{"stop_loss_order_id":"123","take_profit_order_id":"456"},"status":"MAPPED","trade_history_verified":true}')
        again = reopened.register_submission(**intent)
        self.assertFalse(again["submission_claimed"])

    def test_conflicting_claim_is_rejected(self):
        self.ledger.register_submission(**self.intent)
        changed = dict(self.intent, requested_quantity="0.02")
        with self.assertRaises(TimeExitLedgerError):
            self.ledger.register_submission(**changed)

    def test_ack_and_filled_requires_flat_readback(self):
        self.ledger.register_submission(**self.intent)
        self.ledger.mark_acknowledged(
            position_key=self.intent["position_key"], exchange_order_id="98765"
        )
        filled = self.ledger.reconcile(
            position_key=self.intent["position_key"],
            exchange_status="FILLED", executed_quantity="0.01",
            exchange_order_id="98765",
        )
        self.assertEqual(filled["state"], "FILLED_PENDING_FLAT_READBACK")
        with self.assertRaises(TimeExitLedgerError):
            self.ledger.verify_flat(
                position_key=self.intent["position_key"],
                exchange_order_status="FILLED", executed_quantity="0.01",
                position_quantity="0.01", available_quantity="0.01",
                active_protection_order_count=0,
            )
        verified = self.ledger.verify_flat(
            position_key=self.intent["position_key"],
            exchange_order_status="FILLED", executed_quantity="0.01",
            position_quantity="0", available_quantity="0",
            active_protection_order_count=0,
        )
        self.assertEqual(verified["state"], "VERIFIED")

    def test_partial_fill_is_not_verified(self):
        self.ledger.register_submission(**self.intent)
        result = self.ledger.reconcile(
            position_key=self.intent["position_key"],
            exchange_status="PARTIALLY_FILLED", executed_quantity="0.004",
        )
        self.assertEqual(result["state"], "PARTIALLY_FILLED")
        with self.assertRaises(TimeExitLedgerError):
            self.ledger.verify_flat(
                position_key=self.intent["position_key"],
                exchange_order_status="FILLED", executed_quantity="0.01",
                position_quantity="0", available_quantity="0",
                active_protection_order_count=0,
            )

    def test_partial_fill_can_be_marked_ambiguous_after_uncertain_flat_readback(self):
        self.ledger.register_submission(**self.intent)
        self.ledger.reconcile(
            position_key=self.intent["position_key"],
            exchange_status="PARTIALLY_FILLED", executed_quantity="0.004",
        )
        result = self.ledger.mark_ambiguous(
            position_key=self.intent["position_key"],
            detail="flat_readback_does_not_match_terminal_order",
        )
        self.assertEqual(result["state"], "AMBIGUOUS")
        self.assertEqual(result["executed_quantity"], "0.004")

    def test_overfill_and_fill_regression_are_rejected(self):
        self.ledger.register_submission(**self.intent)
        with self.assertRaises(TimeExitLedgerError):
            self.ledger.reconcile(
                position_key=self.intent["position_key"],
                exchange_status="FILLED", executed_quantity="0.02",
            )
        self.ledger.reconcile(
            position_key=self.intent["position_key"],
            exchange_status="PARTIALLY_FILLED", executed_quantity="0.004",
        )
        with self.assertRaises(TimeExitLedgerError):
            self.ledger.reconcile(
                position_key=self.intent["position_key"],
                exchange_status="PARTIALLY_FILLED", executed_quantity="0.003",
            )

    def test_remaining_protection_blocks_verification(self):
        self.ledger.register_submission(**self.intent)
        self.ledger.reconcile(
            position_key=self.intent["position_key"],
            exchange_status="FILLED", executed_quantity="0.01",
        )
        with self.assertRaises(TimeExitLedgerError):
            self.ledger.verify_flat(
                position_key=self.intent["position_key"],
                exchange_order_status="FILLED", executed_quantity="0.01",
                position_quantity="0", available_quantity="0",
                active_protection_order_count=1,
            )


if __name__ == "__main__":
    unittest.main()
