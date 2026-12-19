"""Persistence tests for the isolated SQLite order ledger."""
from decimal import Decimal
import os
import tempfile
import unittest

from app.live_execution import (
    ContractFilters,
    OrderLifecycleError,
    OrderState,
    prepare_order_intent,
)
from app.order_ledger import SQLiteOrderLedger


class SQLiteOrderLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = os.path.join(self.temp_dir.name, "isolated-ledger.sqlite3")
        self.ledger = SQLiteOrderLedger(self.database_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def intent(self, client_order_id="persist_001", price="100"):
        return prepare_order_intent(
            symbol="BTCUSDT",
            side="BUY",
            order_type="LIMIT",
            quantity="1",
            price=price,
            client_order_id=client_order_id,
            filters=ContractFilters(
                tick_size=Decimal("0.1"),
                step_size=Decimal("0.001"),
                min_qty=Decimal("0.001"),
                max_qty=Decimal("100"),
            ),
        )

    def reopen(self):
        return SQLiteOrderLedger(self.database_path)

    def test_connections_are_closed_after_ledger_operations(self):
        import sqlite3

        opened = []
        original_connect = self.ledger._connect

        def tracked_connect():
            connection = original_connect()
            opened.append(connection)
            return connection

        self.ledger._connect = tracked_connect
        self.ledger.register_submission(self.intent())
        self.ledger.acknowledge("persist_001", "exchange-persist-1")
        self.ledger.get("persist_001")

        self.assertGreaterEqual(len(opened), 3)
        for connection in opened:
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")

    def test_state_survives_reopen(self):
        self.ledger.register_submission(self.intent())
        self.ledger.acknowledge("persist_001", "exchange-persist-1")
        self.ledger.apply_exchange_update(
            "persist_001", status="PARTIALLY_FILLED", executed_quantity="0.4"
        )
        reopened = self.reopen().get("persist_001")
        self.assertEqual(reopened.state, OrderState.PARTIALLY_FILLED)
        self.assertEqual(reopened.executed_quantity, Decimal("0.4"))
        self.assertEqual(reopened.exchange_order_id, "exchange-persist-1")

    def test_duplicate_registration_is_idempotent_and_conflict_is_rejected(self):
        first = self.ledger.register_submission(self.intent())
        second = self.reopen().register_submission(self.intent())
        self.assertEqual(first.intent, second.intent)
        with self.assertRaisesRegex(OrderLifecycleError, "client_order_id_conflict"):
            self.ledger.register_submission(self.intent("persist_001", price="101"))

    def test_cancel_intent_and_unknown_state_survive_restart_and_reconcile(self):
        self.ledger.register_submission(self.intent())
        self.ledger.acknowledge("persist_001", "exchange-persist-1")
        self.ledger.apply_exchange_update(
            "persist_001", status="PARTIALLY_FILLED", executed_quantity="0.25"
        )
        self.ledger.request_cancel("persist_001")
        self.ledger.mark_unknown("persist_001")
        reopened = self.reopen()
        self.assertEqual(reopened.get("persist_001").state, OrderState.UNKNOWN)
        updated = reopened.acknowledge("persist_001", "exchange-persist-1")
        self.assertEqual(updated.state, OrderState.CANCEL_PENDING)
        self.assertEqual(updated.executed_quantity, Decimal("0.25"))

    def test_storage_failure_rolls_back_order_transition_after_reopen(self):
        import sqlite3

        self.ledger.register_submission(self.intent())
        self.ledger.acknowledge("persist_001", "exchange-persist-1")

        connection = sqlite3.connect(self.database_path)
        try:
            connection.execute(
                """
                CREATE TRIGGER reject_ledger_update
                BEFORE UPDATE ON samer_order_ledger
                BEGIN
                    SELECT RAISE(ABORT, 'simulated_storage_failure');
                END
                """
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated_storage_failure"):
            self.ledger.apply_exchange_update(
                "persist_001", status="PARTIALLY_FILLED", executed_quantity="0.4"
            )

        check = sqlite3.connect(self.database_path)
        try:
            row = check.execute(
                "SELECT state, executed_quantity FROM samer_order_ledger WHERE client_order_id = ?",
                ("persist_001",),
            ).fetchone()
        finally:
            check.close()
        self.assertEqual(row, (OrderState.ACKNOWLEDGED.value, "0"))

    def test_fill_regression_is_rejected_without_mutating_persisted_state(self):
        self.ledger.register_submission(self.intent())
        self.ledger.apply_exchange_update(
            "persist_001", status="PARTIALLY_FILLED", executed_quantity="0.5"
        )
        with self.assertRaisesRegex(OrderLifecycleError, "executed_quantity_regressed"):
            self.ledger.apply_exchange_update(
                "persist_001", status="PARTIALLY_FILLED", executed_quantity="0.4"
            )
        self.assertEqual(
            self.reopen().get("persist_001").executed_quantity, Decimal("0.5")
        )

    def test_exchange_order_id_is_unique_across_records(self):
        self.ledger.register_submission(self.intent("persist_001"))
        self.ledger.register_submission(self.intent("persist_002"))
        self.ledger.acknowledge("persist_001", "exchange-shared")
        with self.assertRaisesRegex(OrderLifecycleError, "exchange_order_id_conflict"):
            self.ledger.acknowledge("persist_002", "exchange-shared")
        self.assertIsNone(self.ledger.get("persist_002").exchange_order_id)

    def test_concurrent_duplicate_registration_is_serialized_and_idempotent(self):
        from concurrent.futures import ThreadPoolExecutor

        intent = self.intent("persist_concurrent")

        def register_once(_):
            return SQLiteOrderLedger(self.database_path).register_submission(intent)

        with ThreadPoolExecutor(max_workers=8) as pool:
            records = list(pool.map(register_once, range(16)))

        self.assertEqual(len(records), 16)
        self.assertTrue(all(record.intent == intent for record in records))
        self.assertEqual(
            SQLiteOrderLedger(self.database_path).get("persist_concurrent").state,
            OrderState.SUBMITTING,
        )

    def test_terminal_state_remains_immutable_after_restart(self):
        self.ledger.register_submission(self.intent())
        self.ledger.apply_exchange_update(
            "persist_001", status="FILLED", executed_quantity="1"
        )
        reopened = self.reopen()
        with self.assertRaisesRegex(OrderLifecycleError, "terminal_order_update_conflict"):
            reopened.apply_exchange_update(
                "persist_001", status="CANCELED", executed_quantity="1"
            )
        self.assertEqual(reopened.get("persist_001").state, OrderState.FILLED)


if __name__ == "__main__":
    unittest.main()
