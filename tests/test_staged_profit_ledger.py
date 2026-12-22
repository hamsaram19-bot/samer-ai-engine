import os
import tempfile
import unittest
from decimal import Decimal

from app.staged_profit_ledger import (
    SQLiteStagedProfitLedger, StagedProfitLifecycleError,
)


class StagedProfitLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp.name, "staged.db")
        self.ledger = SQLiteStagedProfitLedger(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def _register(self, **overrides):
        args = {
            "position_key": "BTC-SWAP-USDT|LONG|entry-123",
            "stage": "P1",
            "symbol": "BTC-SWAP-USDT",
            "position_side": "LONG",
            "client_order_id": "samer-stage-p1-123",
            "requested_quantity": "0.25",
            "expected_remaining_quantity": "0.75",
        }
        args.update(overrides)
        return self.ledger.register_submission(**args)

    def test_registration_is_durable_and_idempotent_without_reopening_intent(self):
        first = self._register()
        self.assertEqual(first["state"], "SUBMITTING")
        second = SQLiteStagedProfitLedger(self.path).register_submission(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            symbol="BTC-SWAP-USDT", position_side="LONG",
            client_order_id="samer-stage-p1-123", requested_quantity="0.25",
            expected_remaining_quantity="0.75",
        )
        self.assertEqual(second["state"], "SUBMITTING")
        with self.assertRaises(StagedProfitLifecycleError):
            self._register(client_order_id="new-client-id")

    def test_duplicate_registration_does_not_grant_second_submission_claim(self):
        first = self._register()
        second = SQLiteStagedProfitLedger(self.path).register_submission(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            symbol="BTC-SWAP-USDT", position_side="LONG",
            client_order_id="samer-stage-p1-123", requested_quantity="0.25",
            expected_remaining_quantity="0.75",
        )
        self.assertIs(first["submission_claimed"], True)
        self.assertIs(second["submission_claimed"], False)
        self.assertEqual(first["state"], "SUBMITTING")
        self.assertEqual(second["state"], "SUBMITTING")

    def test_acknowledgement_does_not_complete_stage(self):
        self._register()
        record = self.ledger.mark_acknowledged(
            position_key="BTC-SWAP-USDT|LONG|entry-123",
            stage="P1", exchange_order_id="order-1",
        )
        self.assertEqual(record["state"], "ACKNOWLEDGED")
        self.assertNotEqual(record["state"], "VERIFIED")

    def test_only_exact_filled_quantity_verifies_stage(self):
        self._register()
        record = self.ledger.reconcile(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            exchange_status="FILLED", executed_quantity="0.20",
            exchange_order_id="order-1",
        )
        self.assertEqual(record["state"], "PARTIALLY_FILLED")
        record = self.ledger.reconcile(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            exchange_status="FILLED", executed_quantity="0.25",
            exchange_order_id="order-1",
        )
        self.assertEqual(record["state"], "FILLED_PENDING_PROTECTION")
        self.assertEqual(Decimal(record["executed_quantity"]), Decimal("0.25"))
        record = self.ledger.verify_filled_stage(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            position_quantity="0.75", available_quantity="0.75",
            stop_protection_quantity="0.75", take_profit_protection_quantity="0.75",
        )
        self.assertEqual(record["state"], "VERIFIED")
        self.assertEqual(record["position_verified_quantity"], "0.75")

    def test_protection_resize_attempt_is_durable_and_not_retried(self):
        self._register()
        self.ledger.reconcile(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            exchange_status="FILLED", executed_quantity="0.25",
            exchange_order_id="order-1",
        )
        record = self.ledger.mark_protection_resize_attempted(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
        )
        self.assertEqual(record["state"], "PROTECTION_RESIZE_PENDING_READBACK")
        self.assertIn(record, self.ledger.list_pending())
        with self.assertRaises(StagedProfitLifecycleError):
            self.ledger.mark_protection_resize_attempted(
                position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            )
        verified = self.ledger.verify_filled_stage(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            position_quantity="0.75", available_quantity="0.75",
            stop_protection_quantity="0.75", take_profit_protection_quantity="0.75",
        )
        self.assertEqual(verified["state"], "VERIFIED")

    def test_partial_protection_resize_attempt_is_durable_and_not_retried(self):
        self._register()
        self.ledger.reconcile(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            exchange_status="CANCELED", executed_quantity="0.10",
            exchange_order_id="order-1",
        )
        record = self.ledger.mark_partial_protection_resize_attempted(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
        )
        self.assertEqual(record["state"], "PARTIALLY_FILLED")
        self.assertTrue(record["detail"].startswith("partial_protection_resize_attempted"))
        with self.assertRaises(StagedProfitLifecycleError):
            self.ledger.mark_partial_protection_resize_attempted(
                position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            )
        verified = self.ledger.verify_partial_fill_protection(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            position_quantity="0.90", available_quantity="0.90",
            stop_protection_quantity="0.90", take_profit_protection_quantity="0.90",
        )
        self.assertEqual(verified["state"], "PARTIALLY_FILLED")
        self.assertIn("manual_reconciliation_required", verified["detail"])

    def test_filled_stage_is_not_verified_until_both_protection_legs_match(self):
        self._register()
        self.ledger.reconcile(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            exchange_status="FILLED", executed_quantity="0.25",
            exchange_order_id="order-1",
        )
        with self.assertRaisesRegex(StagedProfitLifecycleError, "quantity_mismatch"):
            self.ledger.verify_filled_stage(
                position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
                position_quantity="0.75", available_quantity="0.75",
                stop_protection_quantity="1", take_profit_protection_quantity="0.75",
            )
        self.assertEqual(
            self.ledger.get("BTC-SWAP-USDT|LONG|entry-123", "P1")["state"],
            "FILLED_PENDING_PROTECTION",
        )

    def test_filled_stage_verification_rejects_position_quantity_mismatch(self):
        self._register()
        self.ledger.reconcile(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            exchange_status="FILLED", executed_quantity="0.25",
            exchange_order_id="order-1",
        )
        with self.assertRaisesRegex(StagedProfitLifecycleError, "quantity_mismatch"):
            self.ledger.verify_filled_stage(
                position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
                position_quantity="0.76", available_quantity="0.76",
                stop_protection_quantity="0.75", take_profit_protection_quantity="0.75",
            )

    def test_unsubmitted_claim_can_be_released_only_before_exchange_write(self):
        self._register()
        self.ledger.release_unsubmitted_submission(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            client_order_id="samer-stage-p1-123",
        )
        self.assertIsNone(self.ledger.get("BTC-SWAP-USDT|LONG|entry-123", "P1"))
        self._register()
        self.ledger.mark_acknowledged(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            exchange_order_id="order-1",
        )
        with self.assertRaisesRegex(StagedProfitLifecycleError, "cannot_release"):
            self.ledger.release_unsubmitted_submission(
                position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
                client_order_id="samer-stage-p1-123",
            )

    def test_pending_intents_are_discoverable_for_reconciliation(self):
        self._register()
        self.assertEqual(len(self.ledger.list_pending()), 1)
        self.ledger.reconcile(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            exchange_status="REJECTED", executed_quantity="0",
        )
        self.assertEqual(self.ledger.list_pending(), [])

    def test_partial_fill_requires_both_protection_legs_to_be_read_back(self):
        self._register()
        self.ledger.reconcile(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            exchange_status="PARTIALLY_FILLED", executed_quantity="0.10",
            exchange_order_id="order-1",
        )
        record = self.ledger.verify_partial_fill_protection(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            position_quantity="0.90", available_quantity="0.90",
            stop_protection_quantity="0.90", take_profit_protection_quantity="0.90",
        )
        self.assertEqual(record["state"], "PARTIALLY_FILLED")
        self.assertIn("manual_reconciliation_required", record["detail"])
        self.assertEqual(record["position_verified_quantity"], "0.90")
        with self.assertRaisesRegex(StagedProfitLifecycleError, "quantity_mismatch"):
            self.ledger.verify_partial_fill_protection(
                position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
                position_quantity="0.90", available_quantity="0.90",
                stop_protection_quantity="0.90", take_profit_protection_quantity="1",
            )

    def test_ambiguous_and_partial_fill_are_fenced(self):
        self._register()
        self.ledger.mark_ambiguous(
            position_key="BTC-SWAP-USDT|LONG|entry-123",
            stage="P1", detail="timeout",
        )
        again = self._register()
        self.assertEqual(again["state"], "AMBIGUOUS")
        record = self.ledger.reconcile(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            exchange_status="PARTIALLY_FILLED", executed_quantity="0.10",
        )
        self.assertEqual(record["state"], "PARTIALLY_FILLED")
        self.assertEqual(self._register()["state"], "PARTIALLY_FILLED")

    def test_rejected_without_fill_is_terminal_and_not_blindly_retried(self):
        self._register()
        record = self.ledger.reconcile(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            exchange_status="REJECTED", executed_quantity="0",
        )
        self.assertEqual(record["state"], "REJECTED")
        self.assertEqual(self._register()["state"], "REJECTED")

    def test_invalid_quantity_and_overfill_rejected(self):
        with self.assertRaises(ValueError):
            self._register(requested_quantity="NaN")
        self._register()
        with self.assertRaises(StagedProfitLifecycleError):
            self.ledger.reconcile(
                position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
                exchange_status="FILLED", executed_quantity="0.26",
            )

    def test_cumulative_fill_quantity_cannot_regress(self):
        self._register()
        self.ledger.reconcile(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            exchange_status="PARTIALLY_FILLED", executed_quantity="0.10",
            exchange_order_id="order-1",
        )
        with self.assertRaisesRegex(StagedProfitLifecycleError, "executed_quantity_regression"):
            self.ledger.reconcile(
                position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
                exchange_status="PARTIALLY_FILLED", executed_quantity="0.05",
                exchange_order_id="order-1",
            )

    def test_exchange_order_identity_cannot_change_during_reconciliation(self):
        self._register()
        self.ledger.reconcile(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            exchange_status="NEW", executed_quantity="0",
            exchange_order_id="order-1",
        )
        with self.assertRaisesRegex(StagedProfitLifecycleError, "exchange_order_id_mismatch"):
            self.ledger.reconcile(
                position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
                exchange_status="FILLED", executed_quantity="0.25",
                exchange_order_id="different-order",
            )

    def test_transaction_guard_rejects_stale_fill_update(self):
        self._register()
        self.ledger.reconcile(
            position_key="BTC-SWAP-USDT|LONG|entry-123", stage="P1",
            exchange_status="PARTIALLY_FILLED", executed_quantity="0.10",
            exchange_order_id="order-1",
        )
        with self.assertRaisesRegex(StagedProfitLifecycleError, "executed_quantity_regression"):
            self.ledger._transition(
                "BTC-SWAP-USDT|LONG|entry-123", "P1",
                {"PARTIALLY_FILLED"}, state="PARTIALLY_FILLED",
                executed_quantity="0.05",
            )

    def test_acknowledgement_cannot_replace_known_exchange_order_id(self):
        self._register()
        self.ledger.mark_acknowledged(
            position_key="BTC-SWAP-USDT|LONG|entry-123",
            stage="P1", exchange_order_id="order-1",
        )
        with self.assertRaisesRegex(StagedProfitLifecycleError, "exchange_order_id_mismatch"):
            self.ledger.mark_acknowledged(
                position_key="BTC-SWAP-USDT|LONG|entry-123",
                stage="P1", exchange_order_id="different-order",
            )

    def test_memory_database_not_allowed(self):
        with self.assertRaises(ValueError):
            SQLiteStagedProfitLedger(":memory:")


if __name__ == "__main__":
    unittest.main()
