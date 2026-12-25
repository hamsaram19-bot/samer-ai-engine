"""Durable, exchange-agnostic ledger for the independent Toobit Spot engine.

This module records intents and exchange observations only. It never submits,
cancels, or amends orders. Ambiguous submissions are quarantined as UNKNOWN and
must be reconciled by exchange order/client ID before any retry is considered.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import sqlite3
from typing import Any


class SpotLedgerError(RuntimeError):
    pass


class SpotIdempotencyConflict(SpotLedgerError):
    pass


class SpotStateConflict(SpotLedgerError):
    pass


@dataclass(frozen=True)
class SpotOrderRecord:
    idempotency_key: str
    client_order_id: str
    symbol: str
    side: str
    order_type: str
    quantity: str
    quote_quantity: str | None
    price: str | None
    state: str
    exchange_order_id: str | None
    executed_quantity: str
    created_at: str
    updated_at: str


class SQLiteSpotOrderLedger:
    """SQLite ledger. Pass the configured persistent DB path explicitly."""

    _STATES = {"INTENT", "SUBMITTING", "UNKNOWN", "OPEN", "PARTIALLY_FILLED",
               "FILLED", "CANCELED", "REJECTED"}
    _TERMINAL = {"FILLED", "CANCELED", "REJECTED"}

    def __init__(self, database_path: str):
        if not isinstance(database_path, str) or not database_path.strip() or database_path == ":memory:":
            raise ValueError("file_backed_spot_database_path_required")
        self.database_path = database_path
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS samer_spot_order_intents (
                    idempotency_key TEXT PRIMARY KEY,
                    client_order_id TEXT NOT NULL UNIQUE,
                    intent_hash TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL CHECK(side IN ('BUY','SELL')),
                    order_type TEXT NOT NULL CHECK(order_type IN ('MARKET','LIMIT','LIMIT_MAKER')),
                    quantity TEXT NOT NULL,
                    quote_quantity TEXT,
                    price TEXT,
                    state TEXT NOT NULL,
                    exchange_order_id TEXT UNIQUE,
                    executed_quantity TEXT NOT NULL DEFAULT '0',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS samer_spot_fills (
                    exchange_trade_id TEXT PRIMARY KEY,
                    exchange_order_id TEXT NOT NULL,
                    client_order_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    price TEXT NOT NULL,
                    quote_quantity TEXT NOT NULL,
                    commission TEXT NOT NULL,
                    commission_asset TEXT NOT NULL,
                    trade_time TEXT,
                    recorded_at TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS samer_spot_fills_order_idx ON samer_spot_fills(exchange_order_id)")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.database_path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _positive(value: Any, field: str, *, allow_zero: bool = False) -> str:
        try:
            number = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            raise SpotLedgerError(f"invalid_{field}") from None
        if not number.is_finite() or (number < 0 if allow_zero else number <= 0):
            raise SpotLedgerError(f"invalid_{field}")
        return format(number, "f")

    @staticmethod
    def _record(row: sqlite3.Row) -> SpotOrderRecord:
        return SpotOrderRecord(**{key: row[key] for key in SpotOrderRecord.__dataclass_fields__})

    def register_intent(self, *, idempotency_key: str, client_order_id: str,
                        symbol: str, side: str, order_type: str, quantity: Any,
                        quote_quantity: Any = None, price: Any = None) -> SpotOrderRecord:
        values = {
            "idempotency_key": str(idempotency_key).strip(),
            "client_order_id": str(client_order_id).strip(),
            "symbol": str(symbol).upper().strip(),
            "side": str(side).upper().strip(),
            "order_type": str(order_type).upper().strip(),
            "quantity": self._positive(quantity, "quantity"),
            "quote_quantity": self._positive(quote_quantity, "quote_quantity") if quote_quantity is not None else None,
            "price": self._positive(price, "price") if price is not None else None,
        }
        if not values["idempotency_key"] or not values["client_order_id"] or not values["symbol"]:
            raise SpotLedgerError("spot_intent_identifiers_required")
        if values["side"] not in {"BUY", "SELL"} or values["order_type"] not in {"MARKET", "LIMIT", "LIMIT_MAKER"}:
            raise SpotLedgerError("unsupported_spot_intent")
        if values["order_type"] == "LIMIT" and values["price"] is None:
            raise SpotLedgerError("limit_price_required")
        if values["order_type"] == "MARKET" and values["price"] is not None:
            raise SpotLedgerError("market_price_forbidden")
        if values["side"] == "BUY" and values["order_type"] == "MARKET" and values["quote_quantity"] is None:
            raise SpotLedgerError("market_buy_quote_quantity_required")
        if values["side"] == "SELL" and values["quote_quantity"] is not None:
            raise SpotLedgerError("sell_quote_quantity_forbidden")
        canonical = json.dumps(values, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM samer_spot_order_intents WHERE idempotency_key=?", (values["idempotency_key"],)).fetchone()
            if row:
                if row["intent_hash"] != digest:
                    conn.rollback()
                    raise SpotIdempotencyConflict("idempotency_key_reused_with_different_intent")
                conn.commit()
                return self._record(row)
            try:
                conn.execute("""
                    INSERT INTO samer_spot_order_intents
                    (idempotency_key,client_order_id,intent_hash,symbol,side,order_type,
                     quantity,quote_quantity,price,state,exchange_order_id,executed_quantity,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,'INTENT',NULL,'0',?,?)
                """, (values["idempotency_key"], values["client_order_id"], digest,
                      values["symbol"], values["side"], values["order_type"], values["quantity"],
                      values["quote_quantity"], values["price"], now, now))
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise SpotIdempotencyConflict("client_order_id_already_used") from None
            row = conn.execute("SELECT * FROM samer_spot_order_intents WHERE idempotency_key=?", (values["idempotency_key"],)).fetchone()
            conn.commit()
            return self._record(row)

    def mark_submitting(self, idempotency_key: str) -> SpotOrderRecord:
        return self._transition(idempotency_key, {"INTENT"}, "SUBMITTING")

    def mark_unknown(self, idempotency_key: str) -> SpotOrderRecord:
        return self._transition(idempotency_key, {"SUBMITTING"}, "UNKNOWN")

    def _transition(self, key: str, allowed: set[str], target: str) -> SpotOrderRecord:
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM samer_spot_order_intents WHERE idempotency_key=?", (key,)).fetchone()
            if row is None:
                conn.rollback()
                raise SpotLedgerError("spot_intent_not_found")
            if row["state"] == target:
                conn.commit()
                return self._record(row)
            if row["state"] not in allowed:
                conn.rollback()
                raise SpotStateConflict("unsafe_spot_order_state_transition")
            conn.execute("UPDATE samer_spot_order_intents SET state=?,updated_at=? WHERE idempotency_key=?", (target, now, key))
            updated = conn.execute("SELECT * FROM samer_spot_order_intents WHERE idempotency_key=?", (key,)).fetchone()
            conn.commit()
            return self._record(updated)

    def record_exchange_update(self, *, idempotency_key: str, state: str,
                               exchange_order_id: str, executed_quantity: Any) -> SpotOrderRecord:
        target = str(state).upper()
        if target not in {"OPEN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "REJECTED"}:
            raise SpotLedgerError("unsupported_exchange_order_state")
        executed = self._positive(executed_quantity, "executed_quantity", allow_zero=True)
        now = self._now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM samer_spot_order_intents WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            if row is None:
                conn.rollback()
                raise SpotLedgerError("spot_intent_not_found")
            if not exchange_order_id:
                conn.rollback()
                raise SpotLedgerError("exchange_order_id_required")
            old_qty = Decimal(row["executed_quantity"])
            new_qty = Decimal(executed)
            total = Decimal(row["quantity"])
            if new_qty < old_qty or new_qty > total:
                conn.rollback()
                raise SpotStateConflict("spot_cumulative_fill_regression_or_overfill")
            if row["state"] in self._TERMINAL and (row["state"] != target or new_qty != old_qty):
                conn.rollback()
                raise SpotStateConflict("terminal_spot_order_is_immutable")
            if target == "FILLED" and new_qty != total:
                conn.rollback()
                raise SpotStateConflict("filled_state_requires_full_quantity")
            if target == "PARTIALLY_FILLED" and not (Decimal("0") < new_qty < total):
                conn.rollback()
                raise SpotStateConflict("partial_fill_quantity_out_of_range")
            if target == "OPEN" and new_qty != 0:
                conn.rollback()
                raise SpotStateConflict("open_state_requires_zero_fill")
            try:
                conn.execute("""
                    UPDATE samer_spot_order_intents
                    SET state=?,exchange_order_id=?,executed_quantity=?,updated_at=?
                    WHERE idempotency_key=?
                """, (target, exchange_order_id, executed, now, idempotency_key))
            except sqlite3.IntegrityError:
                conn.rollback()
                raise SpotStateConflict("exchange_order_id_already_linked") from None
            updated = conn.execute("SELECT * FROM samer_spot_order_intents WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            conn.commit()
            return self._record(updated)

    def record_fill(self, *, exchange_trade_id: str, exchange_order_id: str,
                    client_order_id: str, symbol: str, side: str, quantity: Any,
                    price: Any, quote_quantity: Any, commission: Any,
                    commission_asset: str, trade_time: str | None = None) -> bool:
        fields = [exchange_trade_id, exchange_order_id, client_order_id, symbol, side, commission_asset]
        if any(not isinstance(item, str) or not item.strip() for item in fields):
            raise SpotLedgerError("spot_fill_identifiers_required")
        if side.upper() not in {"BUY", "SELL"}:
            raise SpotLedgerError("invalid_spot_fill_side")
        values = (exchange_trade_id, exchange_order_id, client_order_id, symbol.upper(), side.upper(),
                  self._positive(quantity, "fill_quantity"), self._positive(price, "fill_price"),
                  self._positive(quote_quantity, "fill_quote_quantity"),
                  self._positive(commission, "commission", allow_zero=True), commission_asset.upper(),
                  trade_time, self._now())
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            linked = conn.execute("""
                SELECT 1 FROM samer_spot_order_intents
                WHERE client_order_id=? AND exchange_order_id=? AND symbol=? AND side=?
            """, (client_order_id, exchange_order_id, symbol.upper(), side.upper())).fetchone()
            if linked is None:
                conn.rollback()
                raise SpotLedgerError("spot_fill_not_linked_to_exact_order")
            cursor = conn.execute("""
                INSERT OR IGNORE INTO samer_spot_fills
                (exchange_trade_id,exchange_order_id,client_order_id,symbol,side,quantity,price,
                 quote_quantity,commission,commission_asset,trade_time,recorded_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """, values)
            conn.commit()
            return cursor.rowcount == 1

    def get_order(self, idempotency_key: str) -> SpotOrderRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM samer_spot_order_intents WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            return self._record(row) if row else None

    def list_fills(self, exchange_order_id: str) -> list[dict[str, str | None]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM samer_spot_fills WHERE exchange_order_id=? ORDER BY trade_time,exchange_trade_id", (exchange_order_id,)).fetchall()
            return [{key: row[key] for key in row.keys()} for row in rows]
