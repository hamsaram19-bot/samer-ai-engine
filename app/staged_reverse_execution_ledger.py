"""Crash-safe per-stage ledger for a future Toobit close-then-open reversal.

This module is deliberately exchange-agnostic. It persists one-shot claims and
requires independent, fresh exchange readback before allowing the next stage.
It does not submit orders or authorize live trading.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import re
import sqlite3
from typing import Any


class StagedReverseError(RuntimeError):
    """Invalid or unsafe staged-reversal state transition."""


_TERMINAL_ORDER_STATES = {"FILLED", "CANCELED", "PARTIALLY_CANCELED", "REJECTED", "EXPIRED"}
_CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{1,36}")
_SYMBOL = re.compile(r"[A-Z0-9]+-SWAP-USDT")


def _positive(value: Any, name: str, *, zero: bool = False) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"invalid_{name}") from None
    if not number.is_finite() or number < 0 or (not zero and number == 0):
        raise ValueError(f"invalid_{name}")
    return number


class SQLiteStagedReverseLedger:
    """SQLite ledger with atomic single-use close/open submission claims."""

    def __init__(self, database_path: str) -> None:
        if not isinstance(database_path, str) or not database_path.strip() or database_path == ":memory:":
            raise ValueError("file_backed_database_path_required")
        self.database_path = database_path
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS samer_staged_reverse_orders (
                    intent_id TEXT NOT NULL,
                    stage TEXT NOT NULL CHECK(stage IN ('CLOSE','OPEN')),
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL CHECK(side IN ('LONG','SHORT')),
                    quantity TEXT NOT NULL,
                    client_order_id TEXT NOT NULL UNIQUE,
                    request_fingerprint TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN (
                        'PREPARED','SUBMITTING','ACKNOWLEDGED','AMBIGUOUS',
                        'TERMINAL_FILLED','TERMINAL_PARTIAL','TERMINAL_FAILED'
                    )),
                    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count BETWEEN 0 AND 1),
                    exchange_order_id TEXT,
                    exchange_status TEXT,
                    executed_quantity TEXT,
                    flat_snapshot_at TEXT,
                    flat_snapshot_fingerprint TEXT,
                    protected_quantity TEXT,
                    stop_order_id TEXT,
                    take_profit_order_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(intent_id, stage)
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS samer_staged_reverse_state_idx
                ON samer_staged_reverse_orders(state, updated_at)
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
        return dict(row) if row is not None else None

    def get(self, intent_id: str, stage: str) -> dict[str, Any] | None:
        stage = str(stage).upper()
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM samer_staged_reverse_orders WHERE intent_id=? AND stage=?",
                (str(intent_id), stage),
            ).fetchone()
        return self._row(row)

    def create_stage(
        self, *, intent_id: str, stage: str, symbol: str, side: str,
        quantity: Any, client_order_id: str, request_fingerprint: str,
    ) -> dict[str, Any]:
        intent_id, stage = str(intent_id).strip(), str(stage).upper()
        symbol, side = str(symbol).upper(), str(side).upper()
        client_order_id = str(client_order_id)
        fingerprint = str(request_fingerprint).strip()
        qty = _positive(quantity, "quantity")
        if not intent_id or stage not in {"CLOSE", "OPEN"}:
            raise ValueError("invalid_stage_identity")
        if not _SYMBOL.fullmatch(symbol) or side not in {"LONG", "SHORT"}:
            raise ValueError("invalid_symbol_or_side")
        if not _CLIENT_ID.fullmatch(client_order_id) or not fingerprint:
            raise ValueError("invalid_client_identity")
        now = self._now()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                existing = db.execute(
                    "SELECT * FROM samer_staged_reverse_orders WHERE intent_id=? AND stage=?",
                    (intent_id, stage),
                ).fetchone()
                if existing:
                    row = self._row(existing)
                    expected = (symbol, side, str(qty), client_order_id, fingerprint)
                    actual = tuple(row[key] for key in (
                        "symbol", "side", "quantity", "client_order_id", "request_fingerprint"
                    ))
                    if actual != expected:
                        raise StagedReverseError("stage_identity_is_immutable")
                    db.commit()
                    return row
                if stage == "OPEN":
                    close = db.execute(
                        "SELECT * FROM samer_staged_reverse_orders WHERE intent_id=? AND stage='CLOSE'",
                        (intent_id,),
                    ).fetchone()
                    if close is None or close["state"] != "TERMINAL_FILLED":
                        raise StagedReverseError("close_stage_not_fully_filled")
                    if not close["flat_snapshot_at"] or not close["flat_snapshot_fingerprint"]:
                        raise StagedReverseError("fresh_flat_position_readback_required")
                    if symbol != close["symbol"] or side != ({"LONG": "SHORT", "SHORT": "LONG"}[close["side"]]):
                        raise StagedReverseError("open_stage_must_reverse_closed_symbol_and_side")
                    if qty != Decimal(close["executed_quantity"] or "0"):
                        raise StagedReverseError("open_quantity_must_match_confirmed_close_fill")
                db.execute("""
                    INSERT INTO samer_staged_reverse_orders (
                        intent_id,stage,symbol,side,quantity,client_order_id,
                        request_fingerprint,state,attempt_count,created_at,updated_at
                    ) VALUES (?,?,?,?,?,?,?,'PREPARED',0,?,?)
                """, (intent_id, stage, symbol, side, str(qty), client_order_id,
                      fingerprint, now, now))
                db.commit()
            except Exception:
                db.rollback()
                raise
        return self.get(intent_id, stage) or {}

    def claim_submission(self, intent_id: str, stage: str) -> dict[str, Any]:
        """Atomic PREPARED -> SUBMITTING; a second caller can never resubmit."""
        now, stage = self._now(), str(stage).upper()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if stage == "OPEN":
                    close = db.execute(
                        "SELECT state,flat_snapshot_at,flat_snapshot_fingerprint "
                        "FROM samer_staged_reverse_orders WHERE intent_id=? AND stage='CLOSE'",
                        (str(intent_id),),
                    ).fetchone()
                    if close is None or close["state"] != "TERMINAL_FILLED":
                        raise StagedReverseError("close_stage_not_fully_filled")
                    if not close["flat_snapshot_at"] or not close["flat_snapshot_fingerprint"]:
                        raise StagedReverseError("fresh_flat_position_readback_required")
                    try:
                        observed = datetime.fromisoformat(close["flat_snapshot_at"])
                        age = (datetime.now(timezone.utc) - observed).total_seconds()
                    except (TypeError, ValueError):
                        raise StagedReverseError("invalid_flat_snapshot_time") from None
                    if observed.tzinfo is None or not 0 <= age <= 5:
                        raise StagedReverseError("flat_snapshot_not_fresh")
                changed = db.execute("""
                    UPDATE samer_staged_reverse_orders
                    SET state='SUBMITTING', attempt_count=1, updated_at=?
                    WHERE intent_id=? AND stage=? AND state='PREPARED' AND attempt_count=0
                """, (now, str(intent_id), stage)).rowcount
                if changed != 1:
                    raise StagedReverseError("stage_submission_already_claimed_or_missing")
                db.commit()
            except Exception:
                db.rollback()
                raise
        return self.get(intent_id, stage) or {}

    def mark_ambiguous(self, intent_id: str, stage: str) -> dict[str, Any]:
        now, stage = self._now(), str(stage).upper()
        with closing(self._connect()) as db:
            changed = db.execute("""
                UPDATE samer_staged_reverse_orders SET state='AMBIGUOUS', updated_at=?
                WHERE intent_id=? AND stage=? AND state='SUBMITTING' AND attempt_count=1
            """, (now, str(intent_id), stage)).rowcount
        if changed != 1:
            raise StagedReverseError("ambiguous_transition_not_allowed")
        return self.get(intent_id, stage) or {}

    def record_order_readback(
        self, intent_id: str, stage: str, *, exchange_order_id: str,
        exchange_status: str, executed_quantity: Any,
    ) -> dict[str, Any]:
        """Record read-only exchange lookup. Ambiguous stages are never resubmitted."""
        stage, status = str(stage).upper(), str(exchange_status).upper()
        executed = _positive(executed_quantity, "executed_quantity", zero=True)
        exchange_id = str(exchange_order_id).strip()
        if not exchange_id:
            raise StagedReverseError("exchange_order_id_required_for_readback")
        if status not in _TERMINAL_ORDER_STATES and status not in {"NEW", "PARTIALLY_FILLED"}:
            raise StagedReverseError("unknown_exchange_order_status")
        record = self.get(intent_id, stage)
        if record is None or record["state"] not in {"SUBMITTING", "ACKNOWLEDGED", "AMBIGUOUS"}:
            raise StagedReverseError("stage_not_reconcilable")
        if executed > Decimal(record["quantity"]):
            raise StagedReverseError("executed_quantity_exceeds_request")
        if status in {"NEW", "PARTIALLY_FILLED"}:
            target = "ACKNOWLEDGED"
            if executed == Decimal(record["quantity"]):
                raise StagedReverseError("fully_executed_order_must_be_terminal")
        elif status == "FILLED":
            if executed != Decimal(record["quantity"]):
                raise StagedReverseError("filled_status_quantity_mismatch")
            target = "TERMINAL_FILLED"
        elif executed > 0:
            target = "TERMINAL_PARTIAL"
        else:
            target = "TERMINAL_FAILED"
        now = self._now()
        with closing(self._connect()) as db:
            changed = db.execute("""
                UPDATE samer_staged_reverse_orders
                SET state=?,exchange_order_id=?,exchange_status=?,executed_quantity=?,updated_at=?
                WHERE intent_id=? AND stage=? AND state IN ('SUBMITTING','ACKNOWLEDGED','AMBIGUOUS')
            """, (target, exchange_id, status, str(executed), now,
                  str(intent_id), stage)).rowcount
        if changed != 1:
            raise StagedReverseError("stage_readback_race")
        return self.get(intent_id, stage) or {}

    def confirm_close_flat(
        self, intent_id: str, *, position_quantity: Any, available_quantity: Any,
        observed_at: str, snapshot_fingerprint: str,
    ) -> dict[str, Any]:
        """Persist fresh, independent proof that the old side is fully flat."""
        record = self.get(intent_id, "CLOSE")
        if record is None or record["state"] != "TERMINAL_FILLED":
            raise StagedReverseError("close_order_not_fully_filled")
        position, available = (
            _positive(position_quantity, "position_quantity", zero=True),
            _positive(available_quantity, "available_quantity", zero=True),
        )
        if position != 0 or available != 0:
            raise StagedReverseError("old_position_not_flat")
        try:
            observed = datetime.fromisoformat(observed_at)
            age = (datetime.now(timezone.utc) - observed).total_seconds()
        except (TypeError, ValueError):
            raise StagedReverseError("invalid_flat_snapshot_time") from None
        if observed.tzinfo is None or not 0 <= age <= 5:
            raise StagedReverseError("flat_snapshot_not_fresh")
        fingerprint = str(snapshot_fingerprint).strip()
        if not fingerprint:
            raise StagedReverseError("flat_snapshot_fingerprint_required")
        now = self._now()
        with closing(self._connect()) as db:
            changed = db.execute("""
                UPDATE samer_staged_reverse_orders
                SET flat_snapshot_at=?,flat_snapshot_fingerprint=?,updated_at=?
                WHERE intent_id=? AND stage='CLOSE' AND state='TERMINAL_FILLED'
            """, (observed.isoformat(), fingerprint, now, str(intent_id))).rowcount
        if changed != 1:
            raise StagedReverseError("flat_snapshot_record_failed")
        return self.get(intent_id, "CLOSE") or {}

    def confirm_open_protection(
        self, intent_id: str, *, protected_quantity: Any,
        stop_order_id: str, take_profit_order_id: str,
    ) -> dict[str, Any]:
        record = self.get(intent_id, "OPEN")
        if record is None or record["state"] != "TERMINAL_FILLED":
            raise StagedReverseError("open_order_not_fully_filled")
        protected = _positive(protected_quantity, "protected_quantity")
        if protected != Decimal(record["executed_quantity"]):
            raise StagedReverseError("protection_quantity_mismatch")
        stop_id, tp_id = str(stop_order_id).strip(), str(take_profit_order_id).strip()
        if not stop_id or not tp_id or stop_id == tp_id:
            raise StagedReverseError("unique_stop_and_take_profit_ids_required")
        now = self._now()
        with closing(self._connect()) as db:
            changed = db.execute("""
                UPDATE samer_staged_reverse_orders
                SET protected_quantity=?,stop_order_id=?,take_profit_order_id=?,updated_at=?
                WHERE intent_id=? AND stage='OPEN' AND state='TERMINAL_FILLED'
            """, (str(protected), stop_id, tp_id, now, str(intent_id))).rowcount
        if changed != 1:
            raise StagedReverseError("protection_readback_record_failed")
        return self.get(intent_id, "OPEN") or {}

    def is_complete(self, intent_id: str) -> bool:
        close, opened = self.get(intent_id, "CLOSE"), self.get(intent_id, "OPEN")
        if close is None or opened is None:
            return False
        return bool(
            close["state"] == "TERMINAL_FILLED"
            and close["flat_snapshot_at"]
            and close["flat_snapshot_fingerprint"]
            and opened["state"] == "TERMINAL_FILLED"
            and opened["protected_quantity"] == opened["executed_quantity"]
            and opened["stop_order_id"] and opened["take_profit_order_id"]
        )
