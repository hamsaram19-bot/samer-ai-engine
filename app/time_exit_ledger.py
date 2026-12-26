"""Durable idempotency ledger for one SAMER-owned six-hour exit intent.

Persistence only: this module never talks to Toobit and never retries writes.
A full exit is VERIFIED only after the exchange reports the order FILLED and
the position plus all active protective orders read back flat/absent.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import sqlite3
import json
from typing import Any


class TimeExitLedgerError(RuntimeError):
    """Unsafe or conflicting time-exit lifecycle transition."""


def _decimal(value: Any, field: str, *, allow_zero: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"invalid_{field}") from None
    if not result.is_finite() or result < 0 or (not allow_zero and result == 0):
        raise ValueError(f"invalid_{field}")
    return result


class SQLiteTimeExitLedger:
    """File-backed, transactionally serialized time-exit intent ledger."""

    _STATES = {
        "SUBMITTING", "ACKNOWLEDGED", "AMBIGUOUS", "PARTIALLY_FILLED",
        "FILLED_PENDING_FLAT_READBACK", "VERIFIED", "REJECTED", "CANCELLED",
        "BLOCKED",
    }

    def __init__(self, database_path: str) -> None:
        if not isinstance(database_path, str) or not database_path.strip() or database_path == ":memory:":
            raise ValueError("file_backed_database_path_required")
        self.database_path = database_path
        with closing(self._connect()) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS samer_time_exit_intents (
                    position_key TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    position_side TEXT NOT NULL,
                    entry_exchange_order_id TEXT NOT NULL,
                    policy_version TEXT NOT NULL,
                    client_order_id TEXT NOT NULL UNIQUE,
                    requested_quantity TEXT NOT NULL,
                    executed_quantity TEXT NOT NULL DEFAULT '0',
                    exchange_order_id TEXT,
                    exchange_status TEXT,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    detail TEXT,
                    recovery_metadata_json TEXT NOT NULL DEFAULT '{}'
                )
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(samer_time_exit_intents)").fetchall()}
            if "recovery_metadata_json" not in columns:
                db.execute("ALTER TABLE samer_time_exit_intents ADD COLUMN recovery_metadata_json TEXT NOT NULL DEFAULT '{}' ")
            db.execute("""
                CREATE INDEX IF NOT EXISTS samer_time_exit_state_idx
                ON samer_time_exit_intents(state, updated_at)
            """)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.database_path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def get(self, position_key: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM samer_time_exit_intents WHERE position_key=?",
                (str(position_key),),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_pending(self, *, limit: int = 100) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("invalid_pending_time_exit_limit")
        with closing(self._connect()) as db:
            rows = db.execute(
                """SELECT * FROM samer_time_exit_intents
                   WHERE state IN ('SUBMITTING','ACKNOWLEDGED','AMBIGUOUS',
                     'PARTIALLY_FILLED','FILLED_PENDING_FLAT_READBACK')
                   ORDER BY updated_at ASC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def register_submission(
        self, *, position_key: str, symbol: str, position_side: str,
        entry_exchange_order_id: str, policy_version: str,
        client_order_id: str, requested_quantity: Any,
        recovery_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        values = [str(v or "").strip() for v in (
            position_key, symbol, position_side, entry_exchange_order_id,
            policy_version, client_order_id,
        )]
        if any(not v for v in values):
            raise ValueError("time_exit_identity_required")
        key, normalized_symbol, side, entry_id, version, client_id = values
        normalized_symbol, side = normalized_symbol.upper(), side.upper()
        if side not in {"LONG", "SHORT"}:
            raise ValueError("invalid_position_side")
        quantity = _decimal(requested_quantity, "requested_quantity")
        if recovery_metadata is None:
            recovery_metadata = {}
        if not isinstance(recovery_metadata, dict):
            raise ValueError("invalid_time_exit_recovery_metadata")
        metadata_json = json.dumps(recovery_metadata, sort_keys=True, separators=(",", ":"))
        now = self._now()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                existing = db.execute(
                    "SELECT * FROM samer_time_exit_intents WHERE position_key=?",
                    (key,),
                ).fetchone()
                expected = (
                    normalized_symbol, side, entry_id, version, client_id,
                    format(quantity, "f"), metadata_json,
                )
                if existing is not None:
                    record = dict(existing)
                    actual = (
                        record["symbol"], record["position_side"],
                        record["entry_exchange_order_id"], record["policy_version"],
                        record["client_order_id"], record["requested_quantity"],
                        record.get("recovery_metadata_json") or "{}",
                    )
                    if actual != expected:
                        raise TimeExitLedgerError("time_exit_intent_conflict")
                    db.commit()
                    record["submission_claimed"] = False
                    return record
                db.execute(
                    """INSERT INTO samer_time_exit_intents
                    (position_key,symbol,position_side,entry_exchange_order_id,
                     policy_version,client_order_id,requested_quantity,
                     executed_quantity,state,created_at,updated_at,recovery_metadata_json)
                    VALUES (?,?,?,?,?,?,?,'0','SUBMITTING',?,?,?)""",
                    (key, normalized_symbol, side, entry_id, version, client_id,
                     format(quantity, "f"), now, now, metadata_json),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
        record = self.get(key) or {}
        record["submission_claimed"] = True
        return record

    def mark_ambiguous(self, *, position_key: str, detail: str) -> dict[str, Any]:
        return self._transition(
            position_key, {"SUBMITTING", "ACKNOWLEDGED", "PARTIALLY_FILLED"},
            state="AMBIGUOUS", detail=str(detail)[:180],
        )

    def mark_acknowledged(
        self, *, position_key: str, exchange_order_id: str,
    ) -> dict[str, Any]:
        order_id = str(exchange_order_id or "").strip()
        if not order_id:
            raise ValueError("exchange_order_id_required")
        return self._transition(
            position_key, {"SUBMITTING", "AMBIGUOUS"},
            state="ACKNOWLEDGED", exchange_order_id=order_id, detail=None,
        )

    def reconcile(
        self, *, position_key: str, exchange_status: str,
        executed_quantity: Any, exchange_order_id: str | None = None,
    ) -> dict[str, Any]:
        executed = _decimal(executed_quantity, "executed_quantity", allow_zero=True)
        status = str(exchange_status or "").strip().upper()
        if status not in {"NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED",
                          "CANCELLED", "REJECTED", "EXPIRED"}:
            raise ValueError("unsupported_exchange_order_status")
        current = self.get(position_key)
        if current is None:
            raise TimeExitLedgerError("unknown_time_exit_intent")
        requested = Decimal(current["requested_quantity"])
        previous = Decimal(current["executed_quantity"])
        if executed > requested or executed < previous:
            raise TimeExitLedgerError("time_exit_executed_quantity_invalid")
        if status == "FILLED" and executed == requested:
            state, detail = "FILLED_PENDING_FLAT_READBACK", "exchange_fill_requires_flat_and_protection_readback"
        elif status in {"REJECTED", "EXPIRED", "CANCELED", "CANCELLED"} and executed == 0:
            state = "REJECTED" if status == "REJECTED" else "CANCELLED"
            detail = "terminal_without_fill_no_automatic_resubmission"
        elif executed > 0:
            state, detail = "PARTIALLY_FILLED", "partial_fill_requires_manual_or_dedicated_recovery"
        elif status == "NEW":
            state, detail = "ACKNOWLEDGED", None
        else:
            state, detail = "AMBIGUOUS", "exchange_state_not_terminal"
        return self._transition(
            position_key,
            {"SUBMITTING", "ACKNOWLEDGED", "AMBIGUOUS", "PARTIALLY_FILLED"},
            state=state, executed_quantity=format(executed, "f"),
            exchange_status=status, exchange_order_id=str(exchange_order_id or current.get("exchange_order_id") or ""),
            detail=detail,
        )

    def verify_flat(
        self, *, position_key: str, exchange_order_status: str,
        executed_quantity: Any, position_quantity: Any,
        available_quantity: Any, active_protection_order_count: int,
    ) -> dict[str, Any]:
        current = self.get(position_key)
        if current is None:
            raise TimeExitLedgerError("unknown_time_exit_intent")
        requested = Decimal(current["requested_quantity"])
        executed = _decimal(executed_quantity, "executed_quantity", allow_zero=True)
        position = _decimal(position_quantity, "position_quantity", allow_zero=True)
        available = _decimal(available_quantity, "available_quantity", allow_zero=True)
        if str(exchange_order_status).upper() != "FILLED" or executed != requested:
            raise TimeExitLedgerError("exchange_full_fill_not_verified")
        if position != 0 or available != 0:
            raise TimeExitLedgerError("exchange_position_not_flat")
        if isinstance(active_protection_order_count, bool) or active_protection_order_count != 0:
            raise TimeExitLedgerError("active_protection_orders_remain")
        return self._transition(
            position_key, {"FILLED_PENDING_FLAT_READBACK"},
            state="VERIFIED", executed_quantity=format(executed, "f"),
            exchange_status="FILLED", detail=None,
        )

    def update_recovery_metadata(
        self, *, position_key: str, recovery_metadata: dict[str, Any],
    ) -> dict[str, Any]:
        if not isinstance(recovery_metadata, dict):
            raise ValueError("invalid_time_exit_recovery_metadata")
        encoded = json.dumps(recovery_metadata, sort_keys=True, separators=(",", ":"))
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT state FROM samer_time_exit_intents WHERE position_key=?",
                    (str(position_key),),
                ).fetchone()
                if row is None:
                    raise TimeExitLedgerError("unknown_time_exit_intent")
                if row["state"] not in {"PARTIALLY_FILLED", "AMBIGUOUS", "ACKNOWLEDGED"}:
                    raise TimeExitLedgerError("recovery_metadata_update_state_blocked")
                db.execute(
                    "UPDATE samer_time_exit_intents SET recovery_metadata_json=?,updated_at=? WHERE position_key=?",
                    (encoded, self._now(), str(position_key)),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
        return self.get(position_key) or {}

    def _transition(self, position_key: str, allowed: set[str], **fields: Any) -> dict[str, Any]:
        if fields.get("state") not in self._STATES:
            raise ValueError("invalid_time_exit_state")
        allowed_fields = {
            "state", "executed_quantity", "exchange_status",
            "exchange_order_id", "detail",
        }
        if not set(fields).issubset(allowed_fields):
            raise ValueError("invalid_time_exit_transition_fields")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM samer_time_exit_intents WHERE position_key=?",
                    (str(position_key),),
                ).fetchone()
                if row is None:
                    raise TimeExitLedgerError("unknown_time_exit_intent")
                if row["state"] not in allowed:
                    raise TimeExitLedgerError("invalid_time_exit_state_transition")
                if "executed_quantity" in fields:
                    next_qty = Decimal(str(fields["executed_quantity"]))
                    old_qty = Decimal(str(row["executed_quantity"]))
                    requested = Decimal(str(row["requested_quantity"]))
                    if not next_qty.is_finite() or next_qty < old_qty or next_qty > requested:
                        raise TimeExitLedgerError("time_exit_executed_quantity_regression_or_overfill")
                if "exchange_order_id" in fields:
                    old_id = str(row["exchange_order_id"] or "").strip()
                    new_id = str(fields["exchange_order_id"] or "").strip()
                    if old_id and new_id and old_id != new_id:
                        raise TimeExitLedgerError("time_exit_exchange_order_id_mismatch")
                assignments = ["updated_at=?"]
                values: list[Any] = [self._now()]
                for name, value in fields.items():
                    assignments.append(f"{name}=?")
                    values.append(value)
                values.append(str(position_key))
                db.execute(
                    f"UPDATE samer_time_exit_intents SET {', '.join(assignments)} WHERE position_key=?",
                    values,
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
        return self.get(position_key) or {}
