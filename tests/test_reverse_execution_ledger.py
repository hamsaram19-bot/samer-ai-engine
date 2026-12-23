import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.reverse_execution_ledger import (
    ReverseExecutionLifecycleError,
    SQLiteReverseExecutionLedger,
)


class ReverseExecutionLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.temp.name) / "reverse.sqlite3")
        self.ledger = SQLiteReverseExecutionLedger(self.db)

    def tearDown(self):
        self.temp.cleanup()

    def create(self, **kw):
        args = dict(intent_id="intent-1", symbol="BTC-SWAP-USDT",
                    old_side="LONG", new_side="SHORT", quantity="2",
                    account_mode="ONE_WAY", evidence_fingerprint="snapshot-abc")
        args.update(kw)
        return self.ledger.create_intent(**args)

    def approve(self, intent_id="intent-1"):
        record = self.ledger.get(intent_id)
        if not record.get("stop_price"):
            self.ledger.set_protection_plan(
                intent_id, stop_price="105", take_profit_price="90", trigger_by="MARK_PRICE"
            )
        return self.ledger.approve_execution(
            intent_id, confirmation=self.ledger.approval_phrase(intent_id)
        )

    def test_create_is_idempotent_and_durable(self):
        first = self.create()
        again = self.create()
        self.assertTrue(first["created"])
        self.assertFalse(again["created"])
        self.assertEqual(self.ledger.get("intent-1")["state"], "INTENT_RECORDED")
        self.assertFalse(again["execution_authorized"])

    def test_existing_ledger_schema_is_migrated_forward(self):
        with sqlite3.connect(self.db) as db:
            db.execute("DROP TABLE IF EXISTS samer_reverse_execution_intents")
            db.execute("""
                CREATE TABLE samer_reverse_execution_intents (
                    intent_id TEXT PRIMARY KEY, symbol TEXT NOT NULL,
                    old_side TEXT NOT NULL, new_side TEXT NOT NULL,
                    quantity TEXT NOT NULL, account_mode TEXT NOT NULL,
                    evidence_fingerprint TEXT NOT NULL, state TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    exchange_order_id TEXT, old_position_quantity TEXT,
                    new_position_quantity TEXT, protection_stop_id TEXT,
                    protection_take_profit_id TEXT, detail_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                )
            """)
        SQLiteReverseExecutionLedger(self.db)
        with sqlite3.connect(self.db) as db:
            columns = {row[1] for row in db.execute(
                "PRAGMA table_info(samer_reverse_execution_intents)"
            )}
        self.assertIn("protected_quantity", columns)
        self.assertIn("execution_approved_at", columns)
        self.assertIn("execution_approval_consumed_at", columns)

    def test_conflicting_id_and_unknown_mode_fail_closed(self):
        self.create()
        with self.assertRaises(ReverseExecutionLifecycleError):
            self.create(quantity="3")
        with self.assertRaises(ReverseExecutionLifecycleError):
            self.create(intent_id="intent-2", account_mode="UNKNOWN")

    def test_submission_claim_requires_separate_explicit_approval(self):
        self.create()
        with self.assertRaisesRegex(ReverseExecutionLifecycleError, "explicit_execution_approval_required"):
            self.ledger.claim_exchange_submission("intent-1")
        self.assertEqual(self.ledger.get("intent-1")["attempt_count"], 0)
        with self.assertRaisesRegex(ReverseExecutionLifecycleError, "fresh_per_intent_operator_approval_required"):
            self.ledger.claim_exchange_submission("intent-1", execution_approved=True)
        self.approve()
        self.assertTrue(self.ledger.get("intent-1")["execution_authorized"])
        self.ledger.claim_exchange_submission("intent-1", execution_approved=True)

    def test_only_one_submission_claim(self):
        self.create()
        self.approve()
        self.ledger.claim_exchange_submission("intent-1", execution_approved=True)
        with self.assertRaises(ReverseExecutionLifecycleError):
            self.ledger.claim_exchange_submission("intent-1", execution_approved=True)
        self.assertEqual(self.ledger.get("intent-1")["attempt_count"], 1)

    def test_ambiguous_outcome_never_retries(self):
        self.create()
        self.approve()
        self.ledger.claim_exchange_submission("intent-1", execution_approved=True)
        self.ledger.mark_ambiguous("intent-1", reason="request_timeout")
        self.ledger.transition("intent-1", "RECONCILING")
        with self.assertRaises(ReverseExecutionLifecycleError):
            self.ledger.claim_exchange_submission("intent-1", execution_approved=True)

    def test_restart_recovery_lists_all_nonterminal_intents(self):
        self.create()
        self.approve()
        self.ledger.claim_exchange_submission("intent-1", execution_approved=True)
        restarted = SQLiteReverseExecutionLedger(self.db)
        pending = restarted.list_recovery_candidates()
        self.assertEqual([x["intent_id"] for x in pending], ["intent-1"])

    def test_protection_cannot_be_verified_without_readback(self):
        self.create()
        self.approve()
        self.ledger.claim_exchange_submission("intent-1", execution_approved=True)
        self.ledger.transition("intent-1", "ACKNOWLEDGED")
        self.ledger.transition("intent-1", "RECONCILING")
        with self.assertRaisesRegex(ReverseExecutionLifecycleError, "both_position_sides_must_be_reconciled"):
            self.ledger.transition("intent-1", "REVERSED_POSITION_FOUND",
                                    new_position_quantity="2")
        self.ledger.transition("intent-1", "REVERSED_POSITION_FOUND",
                               old_position_quantity="0", new_position_quantity="2")
        self.ledger.transition("intent-1", "PROTECTION_PENDING")
        with self.assertRaises(ReverseExecutionLifecycleError):
            self.ledger.transition("intent-1", "PROTECTION_VERIFIED")
        with self.assertRaisesRegex(ReverseExecutionLifecycleError, "protection_quantity_does_not_match_live_position"):
            self.ledger.transition(
                "intent-1", "PROTECTION_VERIFIED", new_position_quantity="2",
                protected_quantity="1.9", protection_stop_id="sl-1",
                protection_take_profit_id="tp-1")
        result = self.ledger.transition(
            "intent-1", "PROTECTION_VERIFIED", new_position_quantity="2",
            protected_quantity="2", protection_stop_id="sl-1",
            protection_take_profit_id="tp-1")
        self.assertEqual(result["state"], "PROTECTION_VERIFIED")

    def test_protection_cannot_be_started_before_position_reconciliation(self):
        self.create()
        self.approve()
        self.ledger.claim_exchange_submission("intent-1", execution_approved=True)
        self.ledger.transition("intent-1", "ACKNOWLEDGED")
        self.ledger.transition("intent-1", "RECONCILING")
        with self.assertRaises(ReverseExecutionLifecycleError):
            self.ledger.transition("intent-1", "PROTECTION_PENDING")

    def test_approval_is_blocked_until_exact_protection_plan_is_saved(self):
        self.create()
        with self.assertRaisesRegex(ReverseExecutionLifecycleError, "reverse_protection_plan_required_before_approval"):
            self.ledger.approval_phrase("intent-1")
        with self.assertRaisesRegex(ReverseExecutionLifecycleError, "reverse_protection_plan_required_before_approval"):
            self.ledger.approve_execution("intent-1", confirmation="APPROVE")
        self.assertEqual(self.ledger.get("intent-1")["state"], "INTENT_RECORDED")

    def test_approval_phrase_is_intent_specific_and_single_use(self):
        self.create()
        self.ledger.set_protection_plan(
            "intent-1", stop_price="105", take_profit_price="90", trigger_by="MARK_PRICE"
        )
        phrase = self.ledger.approval_phrase("intent-1")
        self.assertIn("BTC-SWAP-USDT LONG->SHORT QTY=2", phrase)
        self.assertIn("STOP=105 TP=90 TRIGGER=MARK_PRICE", phrase)
        with self.assertRaisesRegex(ReverseExecutionLifecycleError, "explicit_intent_confirmation_mismatch"):
            self.ledger.approve_execution("intent-1", confirmation="APPROVE")
        approved = self.ledger.approve_execution("intent-1", confirmation=phrase)
        self.assertTrue(approved["execution_authorized"])
        with self.assertRaisesRegex(ReverseExecutionLifecycleError, "reverse_intent_already_approved"):
            self.ledger.approve_execution("intent-1", confirmation=phrase)

    def test_terminal_state_cannot_transition(self):
        self.create()
        self.ledger.transition("intent-1", "CANCELLED")
        with self.assertRaises(ReverseExecutionLifecycleError):
            self.ledger.transition("intent-1", "SUBMITTING")

    def test_invalid_quantity_and_side_rejected(self):
        with self.assertRaises(ValueError):
            self.create(quantity="NaN")
        with self.assertRaises(ValueError):
            self.create(old_side="BOTH")


if __name__ == "__main__":
    unittest.main()
