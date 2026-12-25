"""Durable risk accounting for SAMER-managed long Spot positions.

Only exchange-evidenced fills may open or reduce a managed position. This module
never submits, amends, or cancels exchange orders.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import sqlite3
from typing import Any


class SpotPositionRiskError(RuntimeError):
    pass


class SQLiteSpotPositionRisk:
    def __init__(self, path: str):
        if not isinstance(path, str) or not path.strip() or path == ":memory:":
            raise ValueError("file_backed_spot_database_path_required")
        self.path = path
        with self.db() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS samer_spot_managed_positions (
                    position_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    base_asset TEXT NOT NULL,
                    quote_asset TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    entry_price TEXT NOT NULL,
                    stop_loss_price TEXT NOT NULL,
                    take_profit_price TEXT NOT NULL,
                    risk_quote TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS samer_spot_one_open_position_per_symbol
                ON samer_spot_managed_positions(symbol) WHERE state='OPEN'
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS samer_spot_position_fill_events (
                    exchange_trade_id TEXT PRIMARY KEY,
                    exchange_order_id TEXT NOT NULL,
                    position_id TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    price TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS samer_spot_position_events_order
                ON samer_spot_position_fill_events(exchange_order_id)
            """)

    def db(self):
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    @staticmethod
    def _d(value: Any, field: str, *, allow_zero: bool = False) -> Decimal:
        try:
            number = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            raise SpotPositionRiskError("invalid_" + field) from None
        if not number.is_finite() or (number < 0 if allow_zero else number <= 0):
            raise SpotPositionRiskError("invalid_" + field)
        return number

    @staticmethod
    def _id(value: Any, field: str) -> str:
        result = str(value or "").strip()
        if not result or len(result) > 128:
            raise SpotPositionRiskError(field + "_required")
        return result

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @classmethod
    def _risk(cls, quantity: Decimal, entry: Decimal, stop: Decimal,
              fee_bps_per_side: Any, slippage_bps_per_side: Any) -> Decimal:
        fee = cls._d(fee_bps_per_side, "fee_bps_per_side", allow_zero=True)
        slip = cls._d(slippage_bps_per_side, "slippage_bps_per_side", allow_zero=True)
        if fee > 100 or slip > 100:
            raise SpotPositionRiskError("position_cost_assumption_out_of_bounds")
        if stop >= entry:
            raise SpotPositionRiskError("spot_long_stop_must_be_below_entry")
        per_unit = (entry - stop) + entry * (fee * 2 + slip * 2) / Decimal("10000")
        return quantity * per_unit

    def record_open_fill(
        self, *, position_id: str, exchange_order_id: str, exchange_trade_id: str,
        symbol: str, base_asset: str, quote_asset: str, quantity: Any, price: Any,
        stop_loss_price: Any, take_profit_price: Any,
        fee_bps_per_side: Any = "5", slippage_bps_per_side: Any = "2",
    ) -> dict[str, Any]:
        pid = self._id(position_id, "position_id")
        oid = self._id(exchange_order_id, "exchange_order_id")
        tid = self._id(exchange_trade_id, "exchange_trade_id")
        sym = self._id(symbol, "symbol").upper()
        base = self._id(base_asset, "base_asset").upper()
        quote = self._id(quote_asset, "quote_asset").upper()
        qty = self._d(quantity, "fill_quantity")
        price = self._d(price, "fill_price")
        stop = self._d(stop_loss_price, "stop_loss_price")
        target = self._d(take_profit_price, "take_profit_price")
        if not (stop < price < target):
            raise SpotPositionRiskError("invalid_spot_long_protection_geometry")
        now = self._now()
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            prior = conn.execute(
                "SELECT * FROM samer_spot_position_fill_events WHERE exchange_trade_id=?",
                (tid,),
            ).fetchone()
            if prior:
                same = (prior["exchange_order_id"], prior["position_id"], prior["side"],
                        prior["quantity"], prior["price"]) == (
                            oid, pid, "BUY", str(qty), str(price))
                if not same:
                    conn.rollback()
                    raise SpotPositionRiskError("exchange_trade_id_reused_with_different_position_fill")
                row = conn.execute(
                    "SELECT * FROM samer_spot_managed_positions WHERE position_id=?", (pid,)
                ).fetchone()
                conn.commit()
                return {"recorded": False, "position": dict(row) if row else None}
            existing = conn.execute(
                "SELECT * FROM samer_spot_managed_positions WHERE position_id=?", (pid,)
            ).fetchone()
            if existing:
                if existing["state"] != "OPEN" or (
                    existing["symbol"], existing["base_asset"], existing["quote_asset"],
                    existing["stop_loss_price"], existing["take_profit_price"]
                ) != (sym, base, quote, str(stop), str(target)):
                    conn.rollback()
                    raise SpotPositionRiskError("managed_position_identity_or_protection_conflict")
                old_qty = Decimal(existing["quantity"])
                new_qty = old_qty + qty
                avg_entry = (old_qty * Decimal(existing["entry_price"]) + qty * price) / new_qty
                risk = self._risk(new_qty, avg_entry, stop, fee_bps_per_side, slippage_bps_per_side)
                conn.execute("""
                    UPDATE samer_spot_managed_positions
                    SET quantity=?,entry_price=?,risk_quote=?,updated_at=? WHERE position_id=?
                """, (str(new_qty), str(avg_entry), str(risk), now, pid))
            else:
                conflict = conn.execute(
                    "SELECT 1 FROM samer_spot_managed_positions WHERE symbol=? AND state='OPEN'",
                    (sym,),
                ).fetchone()
                if conflict:
                    conn.rollback()
                    raise SpotPositionRiskError("another_managed_spot_position_already_open_for_symbol")
                risk = self._risk(qty, price, stop, fee_bps_per_side, slippage_bps_per_side)
                conn.execute("""
                    INSERT INTO samer_spot_managed_positions
                    (position_id,symbol,base_asset,quote_asset,quantity,entry_price,
                     stop_loss_price,take_profit_price,risk_quote,state,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,'OPEN',?,?)
                """, (pid, sym, base, quote, str(qty), str(price), str(stop), str(target),
                      str(risk), now, now))
            conn.execute("""
                INSERT INTO samer_spot_position_fill_events
                (exchange_trade_id,exchange_order_id,position_id,side,quantity,price,recorded_at)
                VALUES (?,?,?,'BUY',?,?,?)
            """, (tid, oid, pid, str(qty), str(price), now))
            row = conn.execute(
                "SELECT * FROM samer_spot_managed_positions WHERE position_id=?", (pid,)
            ).fetchone()
            conn.commit()
            return {"recorded": True, "position": dict(row)}

    def record_close_fill(
        self, *, position_id: str, exchange_order_id: str, exchange_trade_id: str,
        quantity: Any, price: Any, fee_bps_per_side: Any = "5",
        slippage_bps_per_side: Any = "2",
    ) -> dict[str, Any]:
        pid = self._id(position_id, "position_id")
        oid = self._id(exchange_order_id, "exchange_order_id")
        tid = self._id(exchange_trade_id, "exchange_trade_id")
        qty = self._d(quantity, "close_fill_quantity")
        price = self._d(price, "close_fill_price")
        now = self._now()
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            prior = conn.execute(
                "SELECT * FROM samer_spot_position_fill_events WHERE exchange_trade_id=?", (tid,)
            ).fetchone()
            if prior:
                same = (prior["exchange_order_id"], prior["position_id"], prior["side"],
                        prior["quantity"], prior["price"]) == (oid, pid, "SELL", str(qty), str(price))
                if not same:
                    conn.rollback()
                    raise SpotPositionRiskError("exchange_trade_id_reused_with_different_close_fill")
                row = conn.execute(
                    "SELECT * FROM samer_spot_managed_positions WHERE position_id=?", (pid,)
                ).fetchone()
                conn.commit()
                return {"recorded": False, "position": dict(row) if row else None}
            row = conn.execute(
                "SELECT * FROM samer_spot_managed_positions WHERE position_id=?", (pid,)
            ).fetchone()
            if not row or row["state"] != "OPEN":
                conn.rollback()
                raise SpotPositionRiskError("open_managed_spot_position_not_found")
            current = Decimal(row["quantity"])
            if qty > current:
                conn.rollback()
                raise SpotPositionRiskError("spot_close_fill_exceeds_managed_position")
            remaining = current - qty
            if remaining == 0:
                conn.execute("""
                    UPDATE samer_spot_managed_positions
                    SET quantity='0',risk_quote='0',state='CLOSED',updated_at=? WHERE position_id=?
                """, (now, pid))
            else:
                risk = self._risk(
                    remaining, Decimal(row["entry_price"]), Decimal(row["stop_loss_price"]),
                    fee_bps_per_side, slippage_bps_per_side,
                )
                conn.execute("""
                    UPDATE samer_spot_managed_positions
                    SET quantity=?,risk_quote=?,updated_at=? WHERE position_id=?
                """, (str(remaining), str(risk), now, pid))
            conn.execute("""
                INSERT INTO samer_spot_position_fill_events
                (exchange_trade_id,exchange_order_id,position_id,side,quantity,price,recorded_at)
                VALUES (?,?,?,'SELL',?,?,?)
            """, (tid, oid, pid, str(qty), str(price), now))
            updated = conn.execute(
                "SELECT * FROM samer_spot_managed_positions WHERE position_id=?", (pid,)
            ).fetchone()
            conn.commit()
            return {"recorded": True, "position": dict(updated)}

    def open_risk_quote(self) -> Decimal:
        with self.db() as conn:
            rows = conn.execute(
                "SELECT risk_quote FROM samer_spot_managed_positions WHERE state='OPEN'"
            ).fetchall()
        return sum((Decimal(row["risk_quote"]) for row in rows), Decimal("0"))

    def list_open_positions(self) -> list[dict[str, Any]]:
        with self.db() as conn:
            rows = conn.execute(
                "SELECT * FROM samer_spot_managed_positions WHERE state='OPEN' ORDER BY symbol"
            ).fetchall()
        return [dict(row) for row in rows]
