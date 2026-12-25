"""Atomic per-asset Spot balance reservations.

Each new reservation requires a fresh authenticated exchange balance snapshot.
Reservations are durable and never auto-expire: a remote order can remain active
after a process restart or network timeout.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import sqlite3
from typing import Any


class SpotInventoryError(RuntimeError):
    pass


class SpotInsufficientAvailableBalance(SpotInventoryError):
    pass


class SpotReservationConflict(SpotInventoryError):
    pass


@dataclass(frozen=True)
class SpotReservation:
    reservation_key: str
    client_order_id: str
    asset: str
    amount: str
    state: str
    created_at: str
    updated_at: str


class SQLiteSpotInventory:
    _ACTIVE = ("RESERVED", "SUBMITTED", "UNKNOWN")
    _STATES = {"RESERVED", "SUBMITTED", "UNKNOWN", "RELEASED", "CONSUMED"}

    def __init__(self, database_path: str):
        if not isinstance(database_path, str) or not database_path.strip() or database_path == ":memory:":
            raise ValueError("file_backed_spot_database_path_required")
        self.database_path = database_path
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS samer_spot_balance_reservations (
                    reservation_key TEXT PRIMARY KEY,
                    client_order_id TEXT NOT NULL UNIQUE,
                    asset TEXT NOT NULL,
                    amount TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS samer_spot_reservations_asset_state_idx ON samer_spot_balance_reservations(asset,state)")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS samer_spot_reservation_audit (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reservation_key TEXT NOT NULL,
                    from_state TEXT NOT NULL,
                    to_state TEXT NOT NULL,
                    exchange_evidence_id TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                )
            """)

    def _connect(self):
        conn = sqlite3.connect(self.database_path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _amount(value: Any, field: str, *, zero: bool = False) -> Decimal:
        try:
            number = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            raise SpotInventoryError(f"invalid_{field}") from None
        if not number.is_finite() or (number < 0 if zero else number <= 0):
            raise SpotInventoryError(f"invalid_{field}")
        return number

    @staticmethod
    def _time(value: str) -> datetime:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            raise SpotInventoryError("invalid_balance_observation_time") from None
        if parsed.tzinfo is None:
            raise SpotInventoryError("balance_observation_must_be_timezone_aware")
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _record(row: sqlite3.Row) -> SpotReservation:
        return SpotReservation(**{key: row[key] for key in SpotReservation.__dataclass_fields__})

    def reserved_amount(self, asset: str) -> Decimal:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT amount FROM samer_spot_balance_reservations WHERE asset=? AND state IN ('RESERVED','SUBMITTED','UNKNOWN')",
                (asset.upper(),),
            ).fetchall()
        return sum((Decimal(row["amount"]) for row in rows), Decimal("0"))

    def reserve(self, *, reservation_key: str, client_order_id: str, asset: str,
                amount: Any, exchange_available: Any, observed_at: str,
                max_age_seconds: int = 15) -> SpotReservation:
        key, order_id, currency = str(reservation_key).strip(), str(client_order_id).strip(), str(asset).upper().strip()
        if not key or not order_id or not currency or max_age_seconds < 1:
            raise SpotInventoryError("reservation_identifiers_and_positive_freshness_required")
        requested = self._amount(amount, "reservation_amount")
        available = self._amount(exchange_available, "exchange_available_balance", zero=True)
        observed = self._time(observed_at)
        age = (datetime.now(timezone.utc) - observed).total_seconds()
        if age < -2 or age > max_age_seconds:
            raise SpotInventoryError("exchange_balance_observation_stale_or_future")
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM samer_spot_balance_reservations WHERE reservation_key=?", (key,)).fetchone()
            if existing:
                if (existing["client_order_id"] != order_id or existing["asset"] != currency
                        or Decimal(existing["amount"]) != requested):
                    conn.rollback()
                    raise SpotReservationConflict("reservation_key_reused_with_different_payload")
                conn.commit()
                return self._record(existing)
            duplicate = conn.execute("SELECT 1 FROM samer_spot_balance_reservations WHERE client_order_id=?", (order_id,)).fetchone()
            if duplicate:
                conn.rollback()
                raise SpotReservationConflict("client_order_already_has_reservation")
            rows = conn.execute(
                "SELECT amount FROM samer_spot_balance_reservations WHERE asset=? AND state IN ('RESERVED','SUBMITTED','UNKNOWN')",
                (currency,),
            ).fetchall()
            already_reserved = sum((Decimal(row["amount"]) for row in rows), Decimal("0"))
            if requested + already_reserved > available:
                conn.rollback()
                raise SpotInsufficientAvailableBalance("spot_available_balance_after_reservations_insufficient")
            conn.execute("""
                INSERT INTO samer_spot_balance_reservations
                (reservation_key,client_order_id,asset,amount,state,created_at,updated_at)
                VALUES (?,?,?,?, 'RESERVED',?,?)
            """, (key, order_id, currency, format(requested, "f"), now, now))
            row = conn.execute("SELECT * FROM samer_spot_balance_reservations WHERE reservation_key=?", (key,)).fetchone()
            conn.commit()
            return self._record(row)

    def transition(self, reservation_key: str, target: str, *,
                   exchange_evidence_id: str | None = None) -> SpotReservation:
        target = str(target).upper()
        allowed = {
            "RESERVED": {"SUBMITTED", "RELEASED", "UNKNOWN"},
            "SUBMITTED": {"UNKNOWN", "RELEASED", "CONSUMED"},
            "UNKNOWN": {"SUBMITTED", "RELEASED", "CONSUMED"},
        }
        if target not in self._STATES:
            raise SpotInventoryError("unsupported_reservation_state")
        if target in {"RELEASED", "CONSUMED"} and not (exchange_evidence_id and exchange_evidence_id.strip()):
            raise SpotReservationConflict("exchange_evidence_required_to_unlock_balance")
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM samer_spot_balance_reservations WHERE reservation_key=?", (reservation_key,)).fetchone()
            if row is None:
                conn.rollback()
                raise SpotInventoryError("spot_reservation_not_found")
            current = row["state"]
            if current == target:
                conn.commit()
                return self._record(row)
            if target not in allowed.get(current, set()):
                conn.rollback()
                raise SpotReservationConflict("unsafe_reservation_state_transition")
            conn.execute("UPDATE samer_spot_balance_reservations SET state=?,updated_at=? WHERE reservation_key=?", (target, now, reservation_key))
            if target in {"RELEASED", "CONSUMED"}:
                conn.execute("""
                    INSERT INTO samer_spot_reservation_audit
                    (reservation_key,from_state,to_state,exchange_evidence_id,recorded_at)
                    VALUES (?,?,?,?,?)
                """, (reservation_key, current, target, exchange_evidence_id.strip(), now))
            updated = conn.execute("SELECT * FROM samer_spot_balance_reservations WHERE reservation_key=?", (reservation_key,)).fetchone()
            conn.commit()
            return self._record(updated)

    def get(self, reservation_key: str) -> SpotReservation | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM samer_spot_balance_reservations WHERE reservation_key=?", (reservation_key,)).fetchone()
            return self._record(row) if row else None

    def audit(self, reservation_key: str) -> list[dict[str, str]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT reservation_key,from_state,to_state,exchange_evidence_id,recorded_at FROM samer_spot_reservation_audit WHERE reservation_key=? ORDER BY audit_id",
                (reservation_key,),
            ).fetchall()
        return [dict(row) for row in rows]
