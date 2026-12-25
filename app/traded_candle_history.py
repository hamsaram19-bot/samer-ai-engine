"""Durable read-only archive of Toobit USDT-M traded-contract OHLCV candles."""
from __future__ import annotations

import math
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_INTERVAL_MS = {
    "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
    "30m": 1_800_000, "1h": 3_600_000, "2h": 7_200_000,
    "4h": 14_400_000, "6h": 21_600_000, "8h": 28_800_000,
    "12h": 43_200_000, "1d": 86_400_000,
}


class TradedCandleHistoryError(RuntimeError):
    pass


def _path(db_path: str | None = None) -> str:
    value = db_path or os.getenv("SAMER_SQLITE_PATH", "/data/samer.db")
    if value == ":memory:":
        raise TradedCandleHistoryError("durable_traded_candle_storage_required")
    Path(value).parent.mkdir(parents=True, exist_ok=True)
    return value


def _ensure_schema(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA busy_timeout=10000")
    db.execute(
        """CREATE TABLE IF NOT EXISTS samer_traded_contract_candle_history (
            symbol TEXT NOT NULL,
            interval TEXT NOT NULL,
            open_time_ms INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL NOT NULL,
            source TEXT NOT NULL DEFAULT 'TOOBIT_USDT_M_CONTRACT_KLINES',
            updated_at_ms INTEGER NOT NULL,
            PRIMARY KEY(symbol, interval, open_time_ms)
        )"""
    )
    db.execute(
        """CREATE INDEX IF NOT EXISTS idx_samer_traded_contract_candle_lookup
        ON samer_traded_contract_candle_history(symbol, interval, open_time_ms)"""
    )


def persist_traded_contract_candles(
    symbol: str,
    interval: str,
    candles: list[dict[str, Any]],
    *,
    db_path: str | None = None,
    now_ms: int | None = None,
    retention_days: int = 90,
) -> dict[str, Any]:
    """Upsert validated, closed, aligned Toobit contract OHLCV rows."""
    canonical = str(symbol or "").strip().upper()
    if not canonical or interval not in _INTERVAL_MS or not isinstance(candles, list):
        raise TradedCandleHistoryError("invalid_traded_candle_identity")
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or not 1 <= retention_days <= 365:
        raise TradedCandleHistoryError("invalid_traded_candle_retention")
    current_ms = now_ms if now_ms is not None else int(datetime.now(timezone.utc).timestamp() * 1000)
    if isinstance(current_ms, bool) or not isinstance(current_ms, int) or current_ms < 0:
        raise TradedCandleHistoryError("invalid_traded_candle_now")
    interval_ms = _INTERVAL_MS[interval]
    cutoff_ms = current_ms - retention_days * 86_400_000
    rows, skipped, seen = [], 0, set()
    for candle in candles:
        try:
            if not isinstance(candle, dict):
                raise ValueError
            stamp_raw = candle.get("time")
            if isinstance(stamp_raw, bool) or not isinstance(stamp_raw, (int, float)):
                raise ValueError
            if not math.isfinite(float(stamp_raw)) or not float(stamp_raw).is_integer():
                raise ValueError
            stamp = int(stamp_raw)
            values = tuple(float(candle[key]) for key in ("open", "high", "low", "close"))
            volume = float(candle.get("volume", 0))
            opened, high, low, close = values
            if (
                stamp < cutoff_ms or stamp % interval_ms != 0
                or stamp + interval_ms > current_ms or stamp in seen
                or not all(math.isfinite(v) for v in (*values, volume))
                or min(values) <= 0 or volume < 0
                or high < max(opened, close, low)
                or low > min(opened, close, high)
            ):
                raise ValueError
            seen.add(stamp)
            rows.append((canonical, interval, stamp, opened, high, low, close, volume,
                         "TOOBIT_USDT_M_CONTRACT_KLINES", current_ms))
        except (KeyError, TypeError, ValueError, OverflowError):
            skipped += 1
    with sqlite3.connect(_path(db_path), timeout=10) as db:
        _ensure_schema(db)
        if rows:
            db.executemany(
                """INSERT OR REPLACE INTO samer_traded_contract_candle_history
                (symbol, interval, open_time_ms, open, high, low, close, volume, source, updated_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )
        db.execute(
            """DELETE FROM samer_traded_contract_candle_history
            WHERE symbol=? AND interval=? AND open_time_ms<?""",
            (canonical, interval, cutoff_ms),
        )
        count, oldest, newest = db.execute(
            """SELECT COUNT(*), MIN(open_time_ms), MAX(open_time_ms)
            FROM samer_traded_contract_candle_history WHERE symbol=? AND interval=?""",
            (canonical, interval),
        ).fetchone()
    return {
        "symbol": canonical, "interval": interval, "upserted": len(rows),
        "skipped": skipped, "stored_candles": int(count),
        "oldest_candle_ms": int(oldest) if oldest is not None else None,
        "newest_candle_ms": int(newest) if newest is not None else None,
        "retention_days": retention_days,
        "source": "TOOBIT_USDT_M_CONTRACT_KLINES",
    }


def load_traded_contract_candles(
    symbol: str, interval: str = "15m", *, limit: int = 8640,
    db_path: str | None = None,
) -> list[dict[str, Any]]:
    canonical = str(symbol or "").strip().upper()
    if (
        not canonical or interval not in _INTERVAL_MS
        or isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000
    ):
        raise TradedCandleHistoryError("invalid_traded_candle_query")
    with sqlite3.connect(_path(db_path), timeout=10) as db:
        _ensure_schema(db)
        rows = db.execute(
            """SELECT open_time_ms, open, high, low, close, volume
            FROM samer_traded_contract_candle_history
            WHERE symbol=? AND interval=? ORDER BY open_time_ms DESC LIMIT ?""",
            (canonical, interval, limit),
        ).fetchall()
    rows.reverse()
    return [
        {"time": int(r[0]), "open": float(r[1]), "high": float(r[2]),
         "low": float(r[3]), "close": float(r[4]), "volume": float(r[5])}
        for r in rows
    ]


def merge_traded_contract_candles(
    stored: list[dict[str, Any]], exchange: list[dict[str, Any]], *, limit: int,
) -> list[dict[str, Any]]:
    """Merge archived and fresh exchange rows; fresh Toobit rows win duplicates."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
        raise TradedCandleHistoryError("invalid_traded_candle_merge_limit")
    merged: dict[int, dict[str, Any]] = {}
    for source_rows in (stored, exchange):
        for candle in source_rows if isinstance(source_rows, list) else []:
            if isinstance(candle, dict) and isinstance(candle.get("time"), int):
                merged[int(candle["time"])] = candle
    return [merged[stamp] for stamp in sorted(merged)][-limit:]
