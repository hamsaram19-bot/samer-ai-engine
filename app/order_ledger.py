"""Isolated SQLite persistence for the local order reconciliation model.

This ledger is deliberately not wired to the paper engine or exchange adapter.
Callers must provide a dedicated database path; it never opens the paper-trading
database implicitly and contains no network or credential handling.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import sqlite3
from typing import Any

from app.live_execution import (
    LocalOrderReconciliationBook,
    OrderLifecycleError,
    OrderRecord,
    OrderState,
    PreparedOrder,
)


class SQLiteOrderLedger:
    """Durable local order-state ledger with serialized state transitions."""

    def __init__(self, database_path: str) -> None:
        if not isinstance(database_path, str) or not database_path.strip():
            raise ValueError("database_path_required")
        if database_path == ":memory:":
            raise ValueError("file_backed_database_required")
        self.database_path = database_path
        with closing(self._connect()) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS samer_order_ledger (
                    client_order_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    order_type TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    price TEXT,
                    original_quantity TEXT NOT NULL,
                    executed_quantity TEXT NOT NULL,
                    state TEXT NOT NULL,
                    exchange_order_id TEXT,
                    cancel_requested INTEGER NOT NULL CHECK (cancel_requested IN (0, 1)),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS
                    samer_order_ledger_exchange_id_unique
                ON samer_order_ledger(exchange_order_id)
                WHERE exchange_order_id IS NOT NULL
                """
            )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path, timeout=10, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _from_row(row: sqlite3.Row) -> OrderRecord:
        intent = PreparedOrder(
            symbol=row["symbol"],
            side=row["side"],
            order_type=row["order_type"],
            quantity=row["quantity"],
            price=row["price"],
            client_order_id=row["client_order_id"],
        )
        return OrderRecord(
            intent=intent,
            original_quantity=Decimal(row["original_quantity"]),
            executed_quantity=Decimal(row["executed_quantity"]),
            state=OrderState(row["state"]),
            exchange_order_id=row["exchange_order_id"],
            cancel_requested=bool(row["cancel_requested"]),
        )

    @staticmethod
    def _same_intent(record: OrderRecord, intent: PreparedOrder) -> bool:
        return record.intent == intent

    def register_submission(self, intent: PreparedOrder) -> OrderRecord:
        original_quantity = Decimal(intent.quantity)
        now = self._now()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM samer_order_ledger WHERE client_order_id = ?",
                    (intent.client_order_id,),
                ).fetchone()
                if row is not None:
                    existing = self._from_row(row)
                    if not self._same_intent(existing, intent):
                        raise OrderLifecycleError("client_order_id_conflict")
                    connection.commit()
                    return existing
                connection.execute(
                    """
                    INSERT INTO samer_order_ledger (
                        client_order_id, symbol, side, order_type, quantity, price,
                        original_quantity, executed_quantity, state,
                        exchange_order_id, cancel_requested, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, '0', ?, NULL, 0, ?, ?)
                    """,
                    (
                        intent.client_order_id, intent.symbol, intent.side,
                        intent.order_type, intent.quantity, intent.price,
                        str(original_quantity), OrderState.SUBMITTING.value, now, now,
                    ),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return self.get(intent.client_order_id)

    def get(self, client_order_id: str) -> OrderRecord:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM samer_order_ledger WHERE client_order_id = ?",
                (client_order_id,),
            ).fetchone()
        if row is None:
            raise OrderLifecycleError("unknown_client_order_id")
        return self._from_row(row)

    def _transition(self, client_order_id: str, operation: str, *args: Any, **kwargs: Any) -> OrderRecord:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM samer_order_ledger WHERE client_order_id = ?",
                    (client_order_id,),
                ).fetchone()
                if row is None:
                    raise OrderLifecycleError("unknown_client_order_id")
                record = self._from_row(row)
                book = LocalOrderReconciliationBook()
                book.restore_record(record)
                updated = getattr(book, operation)(client_order_id, *args, **kwargs)
                connection.execute(
                    """
                    UPDATE samer_order_ledger
                    SET executed_quantity = ?, state = ?, exchange_order_id = ?,
                        cancel_requested = ?, updated_at = ?
                    WHERE client_order_id = ?
                    """,
                    (
                        str(updated.executed_quantity), updated.state.value,
                        updated.exchange_order_id, int(updated.cancel_requested),
                        self._now(), client_order_id,
                    ),
                )
                connection.commit()
                return updated
            except sqlite3.IntegrityError as exc:
                connection.rollback()
                if "samer_order_ledger.exchange_order_id" in str(exc):
                    raise OrderLifecycleError("exchange_order_id_conflict") from exc
                raise
            except Exception:
                connection.rollback()
                raise

    def acknowledge(self, client_order_id: str, exchange_order_id: str) -> OrderRecord:
        return self._transition(client_order_id, "acknowledge", exchange_order_id)

    def request_cancel(self, client_order_id: str) -> OrderRecord:
        return self._transition(client_order_id, "request_cancel")

    def mark_unknown(self, client_order_id: str) -> OrderRecord:
        return self._transition(client_order_id, "mark_unknown")

    def apply_exchange_update(
        self, client_order_id: str, *, status: str, executed_quantity: Any
    ) -> OrderRecord:
        return self._transition(
            client_order_id, "apply_exchange_update",
            status=status, executed_quantity=executed_quantity,
        )
