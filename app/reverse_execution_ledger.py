"""Durable, fail-closed lifecycle ledger for Toobit reverse-position intents.

This module deliberately does not call an exchange or authorize a live order.
A reverse endpoint may close the old position before failing to open the new one;
therefore every exchange write is single-shot and ambiguous outcomes require
read-only reconciliation. No timeout or restart path may resubmit an intent.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import sqlite3
from typing import Any, Mapping


class ReverseExecutionLifecycleError(RuntimeError):
    """Unsafe or invalid reverse-execution lifecycle operation."""


STATES = frozenset({
    "INTENT_RECORDED",
    "SUBMITTING",
    "AMBIGUOUS",
    "ACKNOWLEDGED",
    "RECONCILING",
    "OLD_POSITION_CLOSED",
    "REVERSED_POSITION_FOUND",
    "PROTECTION_PENDING",
    "PROTECTION_VERIFIED",
    "FAILED_CLOSED",
    "CANCELLED",
})

_TRANSITIONS = {
    "INTENT_RECORDED": {"SUBMITTING", "CANCELLED", "FAILED_CLOSED"},
    "SUBMITTING": {"ACKNOWLEDGED", "AMBIGUOUS", "RECONCILING", "FAILED_CLOSED"},
    "AMBIGUOUS": {"RECONCILING", "FAILED_CLOSED"},
    "ACKNOWLEDGED": {"RECONCILING", "FAILED_CLOSED"},
    "RECONCILING": {
        "OLD_POSITION_CLOSED", "REVERSED_POSITION_FOUND",
        "AMBIGUOUS", "FAILED_CLOSED",
    },
    "OLD_POSITION_CLOSED": {"RECONCILING", "FAILED_CLOSED"},
    "REVERSED_POSITION_FOUND": {"PROTECTION_PENDING", "RECONCILING", "FAILED_CLOSED"},
    "PROTECTION_PENDING": {"RECONCILING", "PROTECTION_VERIFIED", "FAILED_CLOSED"},
    "PROTECTION_VERIFIED": set(),
    "FAILED_CLOSED": set(),
    "CANCELLED": set(),
}
_TERMINAL = {"PROTECTION_VERIFIED", "FAILED_CLOSED", "CANCELLED"}


def _decimal(value: Any, field: str, *, allow_zero: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"invalid_{field}") from None
    if not result.is_finite() or result < 0 or (not allow_zero and result == 0):
        raise ValueError(f"invalid_{field}")
    return result


class SQLiteReverseExecutionLedger:
    """File-backed idempotency ledger; no exchange/network dependencies."""

    def __init__(self, database_path: str) -> None:
        if not isinstance(database_path, str) or not database_path.strip() or database_path == ":memory:":
            raise ValueError("file_backed_database_path_required")
        self.database_path = database_path
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS samer_reverse_execution_intents (
                    intent_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    old_side TEXT NOT NULL,
                    new_side TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    account_mode TEXT NOT NULL,
                    evidence_fingerprint TEXT NOT NULL,
                    state TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count BETWEEN 0 AND 1),
                    exchange_order_id TEXT,
                    old_position_quantity TEXT,
                    new_position_quantity TEXT,
                    protection_stop_id TEXT,
                    protection_take_profit_id TEXT,
                    protected_quantity TEXT,
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            columns = {row[1] for row in db.execute(
                "PRAGMA table_info(samer_reverse_execution_intents)"
            )}
            if "protected_quantity" not in columns:
                db.execute(
                    "ALTER TABLE samer_reverse_execution_intents ADD COLUMN protected_quantity TEXT"
                )
            for column, ddl in (
                ("stop_price", "TEXT"),
                ("take_profit_price", "TEXT"),
                ("trigger_by", "TEXT"),
                ("protection_attempted_at", "TEXT"),
                ("last_reason", "TEXT"),
                ("blocking", "INTEGER NOT NULL DEFAULT 1"),
                ("execution_approved_at", "TEXT"),
                ("execution_approval_consumed_at", "TEXT"),
            ):
                if column not in columns:
                    db.execute(
                        f"ALTER TABLE samer_reverse_execution_intents ADD COLUMN {column} {ddl}"
                    )
            if "blocking" not in columns:
                db.execute("""
                    UPDATE samer_reverse_execution_intents SET blocking=0
                    WHERE state IN ('CANCELLED','PROTECTION_VERIFIED')
                       OR (state='FAILED_CLOSED' AND attempt_count=0)
                """)
            # At most one unresolved reversal per symbol, enforced by SQLite.
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS samer_reverse_one_blocking_symbol_idx
                ON samer_reverse_execution_intents(symbol) WHERE blocking=1
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS samer_reverse_state_updated_idx
                ON samer_reverse_execution_intents(state, updated_at)
            """)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.database_path, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=15000")
        db.execute("PRAGMA synchronous=FULL")
        return db

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        result["detail"] = json.loads(result.pop("detail_json"))
        approved_at = result.get("execution_approved_at")
        authorized = False
        if approved_at and result["state"] == "INTENT_RECORDED" and int(result["attempt_count"]) == 0:
            try:
                approved_time = datetime.fromisoformat(approved_at)
                age = (datetime.now(timezone.utc) - approved_time).total_seconds()
                authorized = 0 <= age <= 300
            except (TypeError, ValueError):
                authorized = False
        result["execution_authorized"] = authorized
        expires_at = None
        if approved_at:
            try:
                expires_at = (datetime.fromisoformat(approved_at) + timedelta(seconds=300)).isoformat()
            except (TypeError, ValueError):
                expires_at = None
        result["execution_approval_expires_at"] = expires_at
        return result

    def create_intent(
        self, *, intent_id: str, symbol: str, old_side: str, new_side: str,
        quantity: Any, account_mode: str, evidence_fingerprint: str,
    ) -> dict[str, Any]:
        identity = [str(x).strip() for x in
                    (intent_id, symbol, old_side, new_side, account_mode, evidence_fingerprint)]
        if any(not x for x in identity):
            raise ValueError("reverse_intent_identity_required")
        intent_id, symbol, old_side, new_side, mode, fingerprint = identity
        symbol, old_side, new_side, mode = symbol.upper(), old_side.upper(), new_side.upper(), mode.upper()
        if old_side not in {"LONG", "SHORT"} or new_side != ({"LONG": "SHORT", "SHORT": "LONG"}[old_side]):
            raise ValueError("invalid_reverse_side_pair")
        if mode != "ONE_WAY":
            raise ReverseExecutionLifecycleError("verified_one_way_mode_required")
        qty = _decimal(quantity, "quantity")
        now = self._now()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                existing = db.execute(
                    "SELECT * FROM samer_reverse_execution_intents WHERE intent_id=?",
                    (intent_id,),
                ).fetchone()
                if existing:
                    record = self._row(existing)
                    expected = (symbol, old_side, new_side, str(qty), mode, fingerprint)
                    actual = tuple(record[k] for k in (
                        "symbol", "old_side", "new_side", "quantity",
                        "account_mode", "evidence_fingerprint",
                    ))
                    if actual != expected:
                        raise ReverseExecutionLifecycleError("reverse_intent_id_conflict")
                    db.commit()
                    record["created"] = False
                    return record
                if db.execute(
                    "SELECT 1 FROM samer_reverse_execution_intents WHERE symbol=? AND blocking=1",
                    (symbol,),
                ).fetchone():
                    raise ReverseExecutionLifecycleError("symbol_has_unresolved_reverse_intent")
                db.execute("""
                    INSERT INTO samer_reverse_execution_intents
                    (intent_id,symbol,old_side,new_side,quantity,account_mode,
                     evidence_fingerprint,state,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,'INTENT_RECORDED',?,?)
                """, (intent_id, symbol, old_side, new_side, str(qty), mode, fingerprint, now, now))
                db.commit()
            except Exception:
                db.rollback()
                raise
        record = self.get(intent_id)
        record["created"] = True
        return record

    def get(self, intent_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM samer_reverse_execution_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
        return self._row(row)

    def list_recovery_candidates(self, *, limit: int = 100) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("invalid_recovery_limit")
        with closing(self._connect()) as db:
            rows = db.execute("""
                SELECT * FROM samer_reverse_execution_intents
                WHERE state NOT IN ('PROTECTION_VERIFIED','FAILED_CLOSED','CANCELLED')
                ORDER BY updated_at ASC LIMIT ?
            """, (limit,)).fetchall()
        return [self._row(row) for row in rows]

    def transition(
        self, intent_id: str, new_state: str, *,
        exchange_order_id: str | None = None,
        old_position_quantity: Any | None = None,
        new_position_quantity: Any | None = None,
        protection_stop_id: str | None = None,
        protection_take_profit_id: str | None = None,
        protected_quantity: Any | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        target = str(new_state).upper()
        if target not in STATES:
            raise ValueError("invalid_reverse_execution_state")
        if detail is not None:
            try:
                encoded_detail = json.dumps(dict(detail), sort_keys=True, separators=(",", ":"), allow_nan=False)
            except (TypeError, ValueError):
                raise ValueError("invalid_reverse_execution_detail") from None
        else:
            encoded_detail = None
        old_qty = str(_decimal(old_position_quantity, "old_position_quantity", allow_zero=True)) if old_position_quantity is not None else None
        new_qty = str(_decimal(new_position_quantity, "new_position_quantity")) if new_position_quantity is not None else None
        stop_id = str(protection_stop_id or "").strip() or None
        tp_id = str(protection_take_profit_id or "").strip() or None
        protected_qty = str(_decimal(protected_quantity, "protected_quantity")) if protected_quantity is not None else None
        if target == "OLD_POSITION_CLOSED" and (old_qty is None or Decimal(old_qty) != 0):
            raise ReverseExecutionLifecycleError("old_position_zero_quantity_readback_required")
        if target == "REVERSED_POSITION_FOUND" and (
            old_qty is None or Decimal(old_qty) != 0 or not new_qty
        ):
            raise ReverseExecutionLifecycleError("both_position_sides_must_be_reconciled")
        if target == "PROTECTION_VERIFIED":
            if not stop_id or not tp_id or not new_qty or not protected_qty:
                raise ReverseExecutionLifecycleError("both_protections_and_position_readback_required")
            if Decimal(new_qty) != Decimal(protected_qty):
                raise ReverseExecutionLifecycleError("protection_quantity_does_not_match_live_position")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM samer_reverse_execution_intents WHERE intent_id=?",
                    (intent_id,),
                ).fetchone()
                if row is None:
                    raise ReverseExecutionLifecycleError("unknown_reverse_intent")
                current = row["state"]
                if target not in _TRANSITIONS[current]:
                    raise ReverseExecutionLifecycleError(f"invalid_transition:{current}->{target}")
                attempt_count = int(row["attempt_count"])
                if target == "SUBMITTING":
                    if current != "INTENT_RECORDED" or attempt_count != 0:
                        raise ReverseExecutionLifecycleError("reverse_submission_already_claimed")
                    attempt_count = 1
                if current in {"AMBIGUOUS", "ACKNOWLEDGED", "RECONCILING", "OLD_POSITION_CLOSED",
                               "REVERSED_POSITION_FOUND", "PROTECTION_PENDING"} and target == "SUBMITTING":
                    raise ReverseExecutionLifecycleError("ambiguous_reverse_must_never_be_retried")
                existing_detail = json.loads(row["detail_json"])
                if encoded_detail is not None:
                    existing_detail.update(json.loads(encoded_detail))
                db.execute("""
                    UPDATE samer_reverse_execution_intents
                    SET state=?, attempt_count=?, exchange_order_id=COALESCE(?,exchange_order_id),
                        old_position_quantity=COALESCE(?,old_position_quantity),
                        new_position_quantity=COALESCE(?,new_position_quantity),
                        protection_stop_id=COALESCE(?,protection_stop_id),
                        protection_take_profit_id=COALESCE(?,protection_take_profit_id),
                        protected_quantity=COALESCE(?,protected_quantity),
                        detail_json=?, updated_at=?, blocking=?
                    WHERE intent_id=?
                """, (target, attempt_count, exchange_order_id, old_qty, new_qty,
                      stop_id, tp_id, protected_qty, json.dumps(existing_detail, sort_keys=True, allow_nan=False),
                      self._now(),
                      0 if target in {"CANCELLED", "PROTECTION_VERIFIED"}
                      or (target == "FAILED_CLOSED" and attempt_count == 0) else 1,
                      intent_id))
                db.commit()
            except Exception:
                db.rollback()
                raise
        return self.get(intent_id) or {}

    def has_blocking_intent(self, symbol: str) -> bool:
        with closing(self._connect()) as db:
            return db.execute(
                "SELECT 1 FROM samer_reverse_execution_intents WHERE symbol=? AND blocking=1",
                (str(symbol).strip().upper(),),
            ).fetchone() is not None

    def list_blocking(self) -> list[dict[str, Any]]:
        """Every intent that still blocks its symbol, for the operator view."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM samer_reverse_execution_intents WHERE blocking=1 "
                "ORDER BY created_at ASC"
            ).fetchall()
        return [self._row(row) for row in rows]

    def set_protection_plan(
        self, intent_id: str, *, stop_price: Any, take_profit_price: Any,
        trigger_by: str = "MARK_PRICE",
    ) -> None:
        """Persist the replacement TP/SL before submission; immutable afterwards."""
        stop = str(_decimal(stop_price, "stop_price"))
        target = str(_decimal(take_profit_price, "take_profit_price"))
        if trigger_by not in {"MARK_PRICE", "CONTRACT_PRICE"}:
            raise ValueError("invalid_trigger_by")
        with closing(self._connect()) as db:
            changed = db.execute("""
                UPDATE samer_reverse_execution_intents
                SET stop_price=?, take_profit_price=?, trigger_by=?, updated_at=?
                WHERE intent_id=? AND state='INTENT_RECORDED' AND stop_price IS NULL
            """, (stop, target, trigger_by, self._now(), intent_id)).rowcount
        if changed != 1:
            raise ReverseExecutionLifecycleError("protection_plan_not_recorded")

    def claim_protection_install(self, intent_id: str) -> bool:
        """Consume the sole TP/SL write claim; False means never write again."""
        with closing(self._connect()) as db:
            return db.execute("""
                UPDATE samer_reverse_execution_intents
                SET protection_attempted_at=?, updated_at=?
                WHERE intent_id=? AND state='PROTECTION_PENDING'
                  AND protection_attempted_at IS NULL
            """, (self._now(), self._now(), intent_id)).rowcount == 1

    def note(self, intent_id: str, reason: str) -> None:
        with closing(self._connect()) as db:
            db.execute(
                "UPDATE samer_reverse_execution_intents SET last_reason=?, updated_at=? WHERE intent_id=?",
                (str(reason)[:160], self._now(), intent_id),
            )

    def release_flat_failure(self, intent_id: str) -> None:
        """Unblock a failed reversal only after both sides were proven flat."""
        with closing(self._connect()) as db:
            db.execute(
                "UPDATE samer_reverse_execution_intents SET blocking=0 "
                "WHERE intent_id=? AND state='FAILED_CLOSED'",
                (intent_id,),
            )

    def cancel_stale_unsubmitted_for_symbol(self, symbol: str, *, keep_intent_id: str) -> int:
        """Supersede only unsubmitted plans when fresh market evidence changes."""
        normalized = str(symbol).strip().upper()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                changed = db.execute(
                    "UPDATE samer_reverse_execution_intents "
                    "SET state='CANCELLED', blocking=0, last_reason='superseded_by_new_market_evidence', "
                    "updated_at=? WHERE symbol=? AND intent_id<>? "
                    "AND state='INTENT_RECORDED' AND attempt_count=0 AND blocking=1",
                    (self._now(), normalized, keep_intent_id),
                ).rowcount
                db.commit()
            except Exception:
                db.rollback()
                raise
        return int(changed)

    def approval_phrase(self, intent_id: str) -> str:
        """Return the exact per-intent phrase an operator must confirm."""
        record = self.get(intent_id)
        if record is None:
            raise ReverseExecutionLifecycleError("unknown_reverse_intent")
        if not (record.get("stop_price") and record.get("take_profit_price") and record.get("trigger_by")):
            raise ReverseExecutionLifecycleError("reverse_protection_plan_required_before_approval")
        return (
            f"APPROVE REVERSE {record['symbol']} "
            f"{record['old_side']}->{record['new_side']} "
            f"QTY={record['quantity']} "
            f"STOP={record['stop_price']} TP={record['take_profit_price']} "
            f"TRIGGER={record['trigger_by']} EVIDENCE={record['evidence_fingerprint']}"
        )

    def approve_execution(self, intent_id: str, *, confirmation: str) -> dict[str, Any]:
        """Persist a one-time, five-minute operator approval for this exact intent."""
        if not isinstance(confirmation, str) or confirmation != self.approval_phrase(intent_id):
            raise ReverseExecutionLifecycleError("explicit_intent_confirmation_mismatch")
        now = self._now()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT state, attempt_count, blocking, execution_approved_at "
                    "FROM samer_reverse_execution_intents WHERE intent_id=?",
                    (intent_id,),
                ).fetchone()
                if row is None:
                    raise ReverseExecutionLifecycleError("unknown_reverse_intent")
                if row["state"] != "INTENT_RECORDED" or int(row["attempt_count"]) != 0 or int(row["blocking"]) != 1:
                    raise ReverseExecutionLifecycleError("reverse_intent_not_approvable")
                if row["execution_approved_at"]:
                    try:
                        age = (datetime.now(timezone.utc) - datetime.fromisoformat(row["execution_approved_at"])).total_seconds()
                    except (TypeError, ValueError):
                        age = 999999
                    if 0 <= age <= 300:
                        raise ReverseExecutionLifecycleError("reverse_intent_already_approved")
                db.execute(
                    "UPDATE samer_reverse_execution_intents SET execution_approved_at=?, "
                    "execution_approval_consumed_at=NULL, updated_at=? "
                    "WHERE intent_id=? AND state='INTENT_RECORDED' AND attempt_count=0",
                    (now, now, intent_id),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
        return self.get(intent_id) or {}

    def claim_exchange_submission(
        self, intent_id: str, *, execution_approved: bool = False,
    ) -> dict[str, Any]:
        """Atomically consume the durable, fresh, per-intent operator approval."""
        if execution_approved is not True:
            raise ReverseExecutionLifecycleError("explicit_execution_approval_required")
        now = self._now()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT state, attempt_count, blocking, execution_approved_at "
                    "FROM samer_reverse_execution_intents WHERE intent_id=?",
                    (intent_id,),
                ).fetchone()
                if row is None:
                    raise ReverseExecutionLifecycleError("unknown_reverse_intent")
                if row["state"] != "INTENT_RECORDED" or int(row["attempt_count"]) != 0 or int(row["blocking"]) != 1:
                    raise ReverseExecutionLifecycleError("reverse_submission_already_claimed")
                approved_at = row["execution_approved_at"]
                try:
                    age = (datetime.now(timezone.utc) - datetime.fromisoformat(approved_at)).total_seconds()
                except (TypeError, ValueError):
                    age = 999999
                if not 0 <= age <= 300:
                    raise ReverseExecutionLifecycleError("fresh_per_intent_operator_approval_required")
                changed = db.execute(
                    "UPDATE samer_reverse_execution_intents SET state='SUBMITTING', attempt_count=1, "
                    "execution_approval_consumed_at=?, updated_at=? "
                    "WHERE intent_id=? AND state='INTENT_RECORDED' AND attempt_count=0",
                    (now, now, intent_id),
                ).rowcount
                if changed != 1:
                    raise ReverseExecutionLifecycleError("reverse_submission_already_claimed")
                db.commit()
            except Exception:
                db.rollback()
                raise
        return self.get(intent_id) or {}

    def mark_ambiguous(self, intent_id: str, *, reason: str) -> dict[str, Any]:
        if not str(reason).strip():
            raise ValueError("ambiguity_reason_required")
        return self.transition(intent_id, "AMBIGUOUS", detail={"ambiguity_reason": str(reason)})

    def mark_failed_closed(self, intent_id: str, *, reason: str) -> dict[str, Any]:
        if not str(reason).strip():
            raise ValueError("failure_reason_required")
        record = self.get(intent_id)
        if record is None:
            raise ReverseExecutionLifecycleError("unknown_reverse_intent")
        return self.transition(intent_id, "FAILED_CLOSED", detail={"failure_reason": str(reason)})
