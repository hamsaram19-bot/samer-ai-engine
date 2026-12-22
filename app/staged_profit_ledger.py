"""Durable idempotency ledger for staged partial-close intents.

This module performs local SQLite persistence only. It never submits orders,
never retries an exchange write, and never marks a stage complete on ACK alone.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import sqlite3
from typing import Any


class StagedProfitLifecycleError(RuntimeError):
    """Invalid or unsafe staged-profit lifecycle transition."""


def _quantity_allow_zero(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"invalid_{field}") from None
    if not result.is_finite() or result < 0:
        raise ValueError(f"invalid_{field}")
    return result


def _quantity(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"invalid_{field}") from None
    if not result.is_finite() or result <= 0:
        raise ValueError(f"invalid_{field}")
    return result


class SQLiteStagedProfitLedger:
    """File-backed, transactionally serialized stage-intent ledger."""

    _STATES = {
        "SUBMITTING", "ACKNOWLEDGED", "AMBIGUOUS", "PARTIALLY_FILLED",
        "FILLED_PENDING_PROTECTION", "PROTECTION_RESIZE_PENDING_READBACK",
        "VERIFIED", "REJECTED", "CANCELLED",
    }

    def __init__(self, database_path: str) -> None:
        if not isinstance(database_path, str) or not database_path.strip() or database_path == ":memory:":
            raise ValueError("file_backed_database_path_required")
        self.database_path = database_path
        with closing(self._connect()) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS samer_staged_profit_intents (
                    position_key TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    position_side TEXT NOT NULL,
                    client_order_id TEXT NOT NULL UNIQUE,
                    requested_quantity TEXT NOT NULL,
                    expected_remaining_quantity TEXT NOT NULL,
                    executed_quantity TEXT NOT NULL DEFAULT '0',
                    position_verified_quantity TEXT,
                    stop_protection_verified_quantity TEXT,
                    take_profit_protection_verified_quantity TEXT,
                    pre_close_stop_order_id TEXT,
                    pre_close_stop_client_order_id TEXT,
                    pre_close_take_profit_order_id TEXT,
                    pre_close_take_profit_client_order_id TEXT,
                    exchange_order_id TEXT,
                    state TEXT NOT NULL,
                    exchange_status TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    detail TEXT,
                    PRIMARY KEY(position_key, stage)
                )
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(samer_staged_profit_intents)")}
            for column in (
                "expected_remaining_quantity", "position_verified_quantity",
                "stop_protection_verified_quantity", "take_profit_protection_verified_quantity",
                "pre_close_stop_order_id", "pre_close_stop_client_order_id",
                "pre_close_take_profit_order_id", "pre_close_take_profit_client_order_id",
            ):
                if column not in columns:
                    db.execute(
                        f"ALTER TABLE samer_staged_profit_intents ADD COLUMN {column} TEXT"
                    )
            db.execute("""
                CREATE INDEX IF NOT EXISTS samer_staged_profit_state_idx
                ON samer_staged_profit_intents(state, updated_at)
            """)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.database_path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _record(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def list_pending(self, *, limit: int = 100) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("invalid_pending_stage_limit")
        with closing(self._connect()) as db:
            rows = db.execute(
                """SELECT * FROM samer_staged_profit_intents
                   WHERE state IN (
                       'SUBMITTING', 'ACKNOWLEDGED', 'AMBIGUOUS',
                       'PARTIALLY_FILLED', 'FILLED_PENDING_PROTECTION',
                       'PROTECTION_RESIZE_PENDING_READBACK'
                   )
                   ORDER BY updated_at ASC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get(self, position_key: str, stage: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM samer_staged_profit_intents WHERE position_key=? AND stage=?",
                (position_key, stage),
            ).fetchone()
        return self._record(row)

    def register_submission(
        self, *, position_key: str, stage: str, symbol: str,
        position_side: str, client_order_id: str, requested_quantity: Any,
        expected_remaining_quantity: Any,
        pre_close_stop_order_id: str | None = None,
        pre_close_stop_client_order_id: str | None = None,
        pre_close_take_profit_order_id: str | None = None,
        pre_close_take_profit_client_order_id: str | None = None,
    ) -> dict[str, Any]:
        values = [str(x).strip() for x in
                  (position_key, stage, symbol, position_side, client_order_id)]
        if any(not x for x in values):
            raise ValueError("staged_profit_intent_identity_required")
        position_key, stage, symbol, side, client_id = values
        symbol, side = symbol.upper(), side.upper()
        if side not in {"LONG", "SHORT"}:
            raise ValueError("invalid_position_side")
        quantity = _quantity(requested_quantity, "requested_quantity")
        expected_remaining = _quantity(expected_remaining_quantity, "expected_remaining_quantity")
        protection_ids = tuple(
            str(value or "").strip()
            for value in (
                pre_close_stop_order_id, pre_close_stop_client_order_id,
                pre_close_take_profit_order_id, pre_close_take_profit_client_order_id,
            )
        )
        if any(protection_ids) and (
            not all(protection_ids) or len(set(protection_ids)) != 4
        ):
            raise ValueError("invalid_pre_close_protection_identities")
        now = self._now()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                existing = db.execute(
                    "SELECT * FROM samer_staged_profit_intents WHERE position_key=? AND stage=?",
                    (position_key, stage),
                ).fetchone()
                if existing is not None:
                    record = dict(existing)
                    expected = (
                        symbol, side, client_id, format(quantity, "f"),
                        format(expected_remaining, "f"), *protection_ids,
                    )
                    actual = (
                        record["symbol"], record["position_side"],
                        record["client_order_id"], record["requested_quantity"],
                        record["expected_remaining_quantity"],
                        record["pre_close_stop_order_id"] or "",
                        record["pre_close_stop_client_order_id"] or "",
                        record["pre_close_take_profit_order_id"] or "",
                        record["pre_close_take_profit_client_order_id"] or "",
                    )
                    if actual != expected:
                        raise StagedProfitLifecycleError("stage_intent_conflict_or_retry_blocked")
                    db.commit()
                    record["submission_claimed"] = False
                    return record
                db.execute("""
                    INSERT INTO samer_staged_profit_intents
                    (position_key, stage, symbol, position_side, client_order_id,
                     requested_quantity, expected_remaining_quantity, executed_quantity,
                     pre_close_stop_order_id, pre_close_stop_client_order_id,
                     pre_close_take_profit_order_id, pre_close_take_profit_client_order_id,
                     state, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, '0', ?, ?, ?, ?, 'SUBMITTING', ?, ?)
                """, (position_key, stage, symbol, side, client_id,
                      format(quantity, "f"), format(expected_remaining, "f"),
                      *protection_ids, now, now))
                db.commit()
            except Exception:
                db.rollback()
                raise
        created = self.get(position_key, stage) or {}
        created["submission_claimed"] = True
        return created

    def release_unsubmitted_submission(
        self, *, position_key: str, stage: str, client_order_id: str,
    ) -> None:
        """Release a claim only when no exchange request could have been sent."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    """SELECT state, client_order_id, exchange_order_id, executed_quantity
                       FROM samer_staged_profit_intents
                       WHERE position_key=? AND stage=?""",
                    (position_key, stage),
                ).fetchone()
                if row is None:
                    raise StagedProfitLifecycleError("unknown_stage_intent")
                if (
                    row["state"] != "SUBMITTING"
                    or row["client_order_id"] != client_order_id
                    or row["exchange_order_id"] not in (None, "")
                    or Decimal(str(row["executed_quantity"])) != 0
                ):
                    raise StagedProfitLifecycleError("cannot_release_exchange_visible_stage_intent")
                db.execute(
                    "DELETE FROM samer_staged_profit_intents WHERE position_key=? AND stage=?",
                    (position_key, stage),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise

    def mark_acknowledged(
        self, *, position_key: str, stage: str, exchange_order_id: str
    ) -> dict[str, Any]:
        order_id = str(exchange_order_id).strip()
        if not order_id:
            raise ValueError("exchange_order_id_required")
        current = self.get(position_key, stage)
        if current is None:
            raise StagedProfitLifecycleError("unknown_stage_intent")
        existing_order_id = str(current.get("exchange_order_id") or "").strip()
        if existing_order_id and existing_order_id != order_id:
            raise StagedProfitLifecycleError("exchange_order_id_mismatch")
        return self._transition(
            position_key, stage, {"SUBMITTING", "AMBIGUOUS"},
            state="ACKNOWLEDGED", exchange_order_id=order_id,
            detail=None,
        )

    def mark_ambiguous(self, *, position_key: str, stage: str, detail: str) -> dict[str, Any]:
        return self._transition(
            position_key, stage, {"SUBMITTING", "ACKNOWLEDGED"},
            state="AMBIGUOUS", detail=str(detail)[:180],
        )

    def reconcile(
        self, *, position_key: str, stage: str, exchange_status: str,
        executed_quantity: Any, exchange_order_id: str | None = None,
    ) -> dict[str, Any]:
        executed = Decimal("0")
        try:
            executed = Decimal(str(executed_quantity))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("invalid_executed_quantity") from None
        if not executed.is_finite() or executed < 0:
            raise ValueError("invalid_executed_quantity")
        status = str(exchange_status).strip().upper()
        if status not in {"NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "CANCELLED", "REJECTED", "EXPIRED"}:
            raise ValueError("unsupported_exchange_order_status")
        current = self.get(position_key, stage)
        if current is None:
            raise StagedProfitLifecycleError("unknown_stage_intent")
        requested = Decimal(current["requested_quantity"])
        previously_executed = Decimal(current["executed_quantity"])
        if executed > requested:
            raise StagedProfitLifecycleError("executed_quantity_exceeds_intent")
        if executed < previously_executed:
            raise StagedProfitLifecycleError("executed_quantity_regression")
        existing_exchange_id = str(current.get("exchange_order_id") or "").strip()
        supplied_exchange_id = str(exchange_order_id or "").strip()
        if existing_exchange_id and supplied_exchange_id and existing_exchange_id != supplied_exchange_id:
            raise StagedProfitLifecycleError("exchange_order_id_mismatch")
        if current["state"] in {"VERIFIED", "REJECTED", "CANCELLED"}:
            if current["state"] == "VERIFIED" and executed == requested and status == "FILLED":
                return current
            raise StagedProfitLifecycleError("terminal_stage_intent_cannot_be_rewritten")
        if current["state"] in {"FILLED_PENDING_PROTECTION", "PROTECTION_RESIZE_PENDING_READBACK"}:
            if executed == requested and status == "FILLED":
                return current
            raise StagedProfitLifecycleError("filled_stage_exchange_state_conflict")
        if status == "FILLED" and executed == requested:
            state = "FILLED_PENDING_PROTECTION"
            detail = "exchange_fill_confirmed_position_and_both_protection_legs_require_readback"
        elif status in {"REJECTED", "EXPIRED", "CANCELED", "CANCELLED"} and executed == 0:
            state = "REJECTED" if status == "REJECTED" else "CANCELLED"
            detail = "exchange_terminal_without_fill"
        elif executed > 0:
            state = "PARTIALLY_FILLED"
            detail = "fill_quantity_not_equal_to_stage_intent"
        elif status in {"NEW", "PARTIALLY_FILLED"}:
            state = "ACKNOWLEDGED"
            detail = None
        else:
            state = "AMBIGUOUS"
            detail = "exchange_status_does_not_prove_stage_completion"
        fields = {
            "state": state, "executed_quantity": format(executed, "f"),
            "exchange_status": status, "detail": detail,
        }
        if exchange_order_id:
            fields["exchange_order_id"] = str(exchange_order_id).strip()
        return self._transition(
            position_key, stage,
            {"SUBMITTING", "ACKNOWLEDGED", "AMBIGUOUS", "PARTIALLY_FILLED", "FILLED_PENDING_PROTECTION"},
            **fields,
        )

    def mark_protection_resize_attempted(
        self, *, position_key: str, stage: str,
    ) -> dict[str, Any]:
        """Persist the one-shot TP/SL resize boundary before exchange mutation."""
        return self._transition(
            position_key, stage, {"FILLED_PENDING_PROTECTION"},
            state="PROTECTION_RESIZE_PENDING_READBACK",
            detail="protection_resize_attempted;exchange_readback_required_no_retry",
        )

    def mark_partial_protection_resize_attempted(
        self, *, position_key: str, stage: str,
    ) -> dict[str, Any]:
        """Persist the one-shot TP/SL resize boundary for a terminal partial fill."""
        current = self.get(position_key, stage)
        if current is None:
            raise StagedProfitLifecycleError("unknown_stage_intent")
        if current["state"] != "PARTIALLY_FILLED":
            raise StagedProfitLifecycleError("stage_is_not_partially_filled")
        if str(current.get("detail") or "").startswith("partial_protection_resize_attempted"):
            raise StagedProfitLifecycleError("partial_protection_resize_already_attempted")
        return self._transition(
            position_key, stage, {"PARTIALLY_FILLED"},
            state="PARTIALLY_FILLED",
            detail="partial_protection_resize_attempted;exchange_readback_required_no_retry",
        )

    def verify_filled_stage(
        self, *, position_key: str, stage: str,
        position_quantity: Any, available_quantity: Any,
        stop_protection_quantity: Any, take_profit_protection_quantity: Any,
    ) -> dict[str, Any]:
        """Mark VERIFIED only after position and both protection legs read back exactly."""
        current = self.get(position_key, stage)
        if current is None:
            raise StagedProfitLifecycleError("unknown_stage_intent")
        if current["state"] not in {"FILLED_PENDING_PROTECTION", "PROTECTION_RESIZE_PENDING_READBACK"}:
            raise StagedProfitLifecycleError("stage_fill_not_pending_protection_verification")
        if current.get("exchange_status") != "FILLED":
            raise StagedProfitLifecycleError("exchange_fill_not_final")
        requested = Decimal(current["requested_quantity"])
        executed = Decimal(current["executed_quantity"])
        expected_remaining = Decimal(current["expected_remaining_quantity"])
        if executed != requested:
            raise StagedProfitLifecycleError("stage_fill_quantity_not_exact")
        observed = {
            "position": _quantity_allow_zero(position_quantity, "position_quantity"),
            "available": _quantity_allow_zero(available_quantity, "available_quantity"),
            "stop": _quantity_allow_zero(stop_protection_quantity, "stop_protection_quantity"),
            "take_profit": _quantity_allow_zero(take_profit_protection_quantity, "take_profit_protection_quantity"),
        }
        if any(value != expected_remaining for value in observed.values()):
            raise StagedProfitLifecycleError("post_close_position_or_protection_quantity_mismatch")
        return self._transition(
            position_key, stage, {"FILLED_PENDING_PROTECTION", "PROTECTION_RESIZE_PENDING_READBACK"},
            state="VERIFIED",
            position_verified_quantity=format(observed["position"], "f"),
            stop_protection_verified_quantity=format(observed["stop"], "f"),
            take_profit_protection_verified_quantity=format(observed["take_profit"], "f"),
            detail=None,
        )

    def verify_partial_fill_protection(
        self, *, position_key: str, stage: str,
        position_quantity: Any, available_quantity: Any,
        stop_protection_quantity: Any, take_profit_protection_quantity: Any,
    ) -> dict[str, Any]:
        """Record protection readback for a partial fill without completing the stage."""
        current = self.get(position_key, stage)
        if current is None:
            raise StagedProfitLifecycleError("unknown_stage_intent")
        if current["state"] != "PARTIALLY_FILLED":
            raise StagedProfitLifecycleError("stage_is_not_partially_filled")
        requested = Decimal(current["requested_quantity"])
        executed = Decimal(current["executed_quantity"])
        pre_close = requested + Decimal(current["expected_remaining_quantity"])
        expected_remaining = pre_close - executed
        if executed <= 0 or executed >= requested or expected_remaining <= 0:
            raise StagedProfitLifecycleError("partial_fill_quantity_not_incomplete")
        observed = {
            "position": _quantity_allow_zero(position_quantity, "position_quantity"),
            "available": _quantity_allow_zero(available_quantity, "available_quantity"),
            "stop": _quantity_allow_zero(stop_protection_quantity, "stop_protection_quantity"),
            "take_profit": _quantity_allow_zero(take_profit_protection_quantity, "take_profit_protection_quantity"),
        }
        if any(value != expected_remaining for value in observed.values()):
            raise StagedProfitLifecycleError("partial_fill_position_or_protection_quantity_mismatch")
        return self._transition(
            position_key, stage, {"PARTIALLY_FILLED"},
            state="PARTIALLY_FILLED",
            position_verified_quantity=format(observed["position"], "f"),
            stop_protection_verified_quantity=format(observed["stop"], "f"),
            take_profit_protection_verified_quantity=format(observed["take_profit"], "f"),
            detail="partial_protection_resize_attempted;verified;partial_fill_protected;stage_incomplete_manual_reconciliation_required",
        )

    def _transition(self, position_key: str, stage: str, allowed: set[str], **fields: Any) -> dict[str, Any]:
        if fields.get("state") not in self._STATES:
            raise ValueError("invalid_staged_profit_state")
        allowed_fields = {
            "state", "exchange_order_id", "executed_quantity",
            "exchange_status", "detail", "position_verified_quantity",
            "stop_protection_verified_quantity",
            "take_profit_protection_verified_quantity",
        }
        if not set(fields).issubset(allowed_fields):
            raise ValueError("invalid_staged_profit_transition_fields")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM samer_staged_profit_intents WHERE position_key=? AND stage=?",
                    (position_key, stage),
                ).fetchone()
                if row is None:
                    raise StagedProfitLifecycleError("unknown_stage_intent")
                if row["state"] not in allowed:
                    raise StagedProfitLifecycleError("invalid_staged_profit_state_transition")
                # Enforce cumulative-fill and exchange-order identity invariants
                # inside the same BEGIN IMMEDIATE transaction as the update.
                # A pre-read-only check in reconcile() is insufficient under
                # concurrent worker/reconciliation calls.
                if "executed_quantity" in fields:
                    try:
                        next_executed = Decimal(str(fields["executed_quantity"]))
                        previous_executed = Decimal(str(row["executed_quantity"]))
                        requested = Decimal(str(row["requested_quantity"]))
                    except (InvalidOperation, TypeError, ValueError):
                        raise ValueError("invalid_executed_quantity") from None
                    if not next_executed.is_finite() or next_executed < 0:
                        raise ValueError("invalid_executed_quantity")
                    if next_executed < previous_executed:
                        raise StagedProfitLifecycleError("executed_quantity_regression")
                    if next_executed > requested:
                        raise StagedProfitLifecycleError("executed_quantity_exceeds_intent")
                if "exchange_order_id" in fields:
                    existing_id = str(row["exchange_order_id"] or "").strip()
                    next_id = str(fields["exchange_order_id"] or "").strip()
                    if existing_id and next_id and existing_id != next_id:
                        raise StagedProfitLifecycleError("exchange_order_id_mismatch")
                assignments = ["updated_at=?"]
                values: list[Any] = [self._now()]
                for key, value in fields.items():
                    assignments.append(f"{key}=?")
                    values.append(value)
                values.extend([position_key, stage])
                db.execute(
                    f"UPDATE samer_staged_profit_intents SET {', '.join(assignments)} "
                    "WHERE position_key=? AND stage=?",
                    values,
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
        return self.get(position_key, stage) or {}
