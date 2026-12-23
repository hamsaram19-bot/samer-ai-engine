"""Tests for the fail-closed staged reverse execution ledger."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.staged_reverse_execution_ledger import (
    SQLiteStagedReverseLedger, StagedReverseError,
)

SYMBOL = "BTC-SWAP-USDT"


class StagedReverseLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "samer.db")
        self.ledger = SQLiteStagedReverseLedger(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def create_close(self):
        return self.ledger.create_stage(
            intent_id="intent-1", stage="CLOSE", symbol=SYMBOL, side="LONG",
            quantity="2", client_order_id="close-1", request_fingerprint="close-fp",
        )

    def close_filled_and_flat(self):
        self.create_close()
        self.ledger.claim_submission("intent-1", "CLOSE")
        self.ledger.record_order_readback(
            "intent-1", "CLOSE", exchange_order_id="101",
            exchange_status="FILLED", executed_quantity="2",
        )
        self.ledger.confirm_close_flat(
            "intent-1", position_quantity="0", available_quantity="0",
            observed_at=datetime.now(timezone.utc).isoformat(),
            snapshot_fingerprint="flat-snapshot-fp",
        )

    def create_open(self):
        return self.ledger.create_stage(
            intent_id="intent-1", stage="OPEN", symbol=SYMBOL, side="SHORT",
            quantity="2", client_order_id="open-1", request_fingerprint="open-fp",
        )

    def test_open_stage_requires_terminal_filled_close_and_flat_readback(self):
        self.create_close()
        with self.assertRaisesRegex(StagedReverseError, "close_stage_not_fully_filled"):
            self.create_open()
        self.ledger.claim_submission("intent-1", "CLOSE")
        self.ledger.record_order_readback(
            "intent-1", "CLOSE", exchange_order_id="101",
            exchange_status="FILLED", executed_quantity="2",
        )
        with self.assertRaisesRegex(StagedReverseError, "fresh_flat_position_readback_required"):
            self.create_open()
        self.ledger.confirm_close_flat(
            "intent-1", position_quantity="0", available_quantity="0",
            observed_at=datetime.now(timezone.utc).isoformat(),
            snapshot_fingerprint="flat-fp",
        )
        self.assertEqual(self.create_open()["state"], "PREPARED")

    def test_open_must_match_symbol_opposite_side_and_filled_quantity(self):
        self.close_filled_and_flat()
        with self.assertRaisesRegex(StagedReverseError, "open_stage_must_reverse_closed_symbol_and_side"):
            self.ledger.create_stage(
                intent_id="intent-1", stage="OPEN", symbol=SYMBOL, side="LONG",
                quantity="2", client_order_id="bad-side", request_fingerprint="fp",
            )
        with self.assertRaisesRegex(StagedReverseError, "open_quantity_must_match_confirmed_close_fill"):
            self.ledger.create_stage(
                intent_id="intent-1", stage="OPEN", symbol=SYMBOL, side="SHORT",
                quantity="1", client_order_id="bad-qty", request_fingerprint="fp",
            )

    def test_close_partial_fill_never_allows_open(self):
        self.create_close()
        self.ledger.claim_submission("intent-1", "CLOSE")
        self.ledger.record_order_readback(
            "intent-1", "CLOSE", exchange_order_id="101",
            exchange_status="PARTIALLY_CANCELED", executed_quantity="1",
        )
        with self.assertRaisesRegex(StagedReverseError, "close_stage_not_fully_filled"):
            self.create_open()

    def test_submission_claim_is_single_use_and_restart_safe(self):
        self.create_close()
        self.ledger.claim_submission("intent-1", "CLOSE")
        restarted = SQLiteStagedReverseLedger(self.path)
        with self.assertRaisesRegex(StagedReverseError, "stage_submission_already_claimed_or_missing"):
            restarted.claim_submission("intent-1", "CLOSE")
        self.assertEqual(restarted.get("intent-1", "CLOSE")["attempt_count"], 1)

    def test_ambiguous_submission_can_only_be_reconciled_not_retried(self):
        self.create_close()
        self.ledger.claim_submission("intent-1", "CLOSE")
        self.ledger.mark_ambiguous("intent-1", "CLOSE")
        with self.assertRaises(StagedReverseError):
            self.ledger.claim_submission("intent-1", "CLOSE")
        result = self.ledger.record_order_readback(
            "intent-1", "CLOSE", exchange_order_id="101",
            exchange_status="FILLED", executed_quantity="2",
        )
        self.assertEqual(result["state"], "TERMINAL_FILLED")

    def test_unknown_status_or_missing_order_id_is_rejected(self):
        self.create_close()
        self.ledger.claim_submission("intent-1", "CLOSE")
        with self.assertRaisesRegex(StagedReverseError, "unknown_exchange_order_status"):
            self.ledger.record_order_readback(
                "intent-1", "CLOSE", exchange_order_id="101",
                exchange_status="MAYBE", executed_quantity="0",
            )
        with self.assertRaisesRegex(StagedReverseError, "filled_status_quantity_mismatch"):
            self.ledger.record_order_readback(
                "intent-1", "CLOSE", exchange_order_id="101",
                exchange_status="FILLED", executed_quantity="1",
            )
        with self.assertRaisesRegex(StagedReverseError, "exchange_order_id_required_for_readback"):
            self.ledger.record_order_readback(
                "intent-1", "CLOSE", exchange_order_id="",
                exchange_status="FILLED", executed_quantity="2",
            )

    def test_future_or_stale_or_nonflat_snapshot_is_rejected(self):
        self.create_close()
        self.ledger.claim_submission("intent-1", "CLOSE")
        self.ledger.record_order_readback(
            "intent-1", "CLOSE", exchange_order_id="101",
            exchange_status="FILLED", executed_quantity="2",
        )
        now = datetime.now(timezone.utc)
        with self.assertRaisesRegex(StagedReverseError, "old_position_not_flat"):
            self.ledger.confirm_close_flat(
                "intent-1", position_quantity="0.1", available_quantity="0",
                observed_at=now.isoformat(), snapshot_fingerprint="fp",
            )
        with self.assertRaisesRegex(StagedReverseError, "flat_snapshot_not_fresh"):
            self.ledger.confirm_close_flat(
                "intent-1", position_quantity="0", available_quantity="0",
                observed_at=(now - timedelta(seconds=30)).isoformat(), snapshot_fingerprint="fp",
            )
        with self.assertRaisesRegex(StagedReverseError, "flat_snapshot_not_fresh"):
            self.ledger.confirm_close_flat(
                "intent-1", position_quantity="0", available_quantity="0",
                observed_at=(now + timedelta(seconds=30)).isoformat(), snapshot_fingerprint="fp",
            )

    def test_open_claim_rechecks_flat_snapshot_freshness(self):
        self.close_filled_and_flat()
        self.create_open()
        stale = (datetime.now(timezone.utc) - timedelta(seconds=20)).isoformat()
        with sqlite3.connect(self.path) as db:
            db.execute(
                "UPDATE samer_staged_reverse_orders SET flat_snapshot_at=? "
                "WHERE intent_id='intent-1' AND stage='CLOSE'",
                (stale,),
            )
        with self.assertRaisesRegex(StagedReverseError, "flat_snapshot_not_fresh"):
            self.ledger.claim_submission("intent-1", "OPEN")
        self.assertEqual(self.ledger.get("intent-1", "OPEN")["state"], "PREPARED")

    def test_complete_requires_open_fill_and_exact_unique_protection(self):
        self.close_filled_and_flat()
        self.create_open()
        self.ledger.claim_submission("intent-1", "OPEN")
        self.ledger.record_order_readback(
            "intent-1", "OPEN", exchange_order_id="202",
            exchange_status="FILLED", executed_quantity="2",
        )
        self.assertFalse(self.ledger.is_complete("intent-1"))
        with self.assertRaisesRegex(StagedReverseError, "protection_quantity_mismatch"):
            self.ledger.confirm_open_protection(
                "intent-1", protected_quantity="1.9",
                stop_order_id="sl-1", take_profit_order_id="tp-1",
            )
        with self.assertRaisesRegex(StagedReverseError, "unique_stop_and_take_profit_ids_required"):
            self.ledger.confirm_open_protection(
                "intent-1", protected_quantity="2",
                stop_order_id="same", take_profit_order_id="same",
            )
        self.ledger.confirm_open_protection(
            "intent-1", protected_quantity="2",
            stop_order_id="sl-1", take_profit_order_id="tp-1",
        )
        self.assertTrue(self.ledger.is_complete("intent-1"))

    def test_stage_identity_is_immutable_and_client_ids_are_unique(self):
        self.create_close()
        with self.assertRaisesRegex(StagedReverseError, "stage_identity_is_immutable"):
            self.ledger.create_stage(
                intent_id="intent-1", stage="CLOSE", symbol=SYMBOL, side="LONG",
                quantity="3", client_order_id="close-1", request_fingerprint="close-fp",
            )
        with self.assertRaises(Exception):
            self.ledger.create_stage(
                intent_id="intent-2", stage="CLOSE", symbol=SYMBOL, side="LONG",
                quantity="2", client_order_id="close-1", request_fingerprint="other-fp",
            )


if __name__ == "__main__":
    unittest.main()
