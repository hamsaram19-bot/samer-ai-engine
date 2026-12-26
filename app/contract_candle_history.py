"""Durable Toobit USDT-M traded-contract OHLCV history for research backtests."""
from __future__ import annotations

import math
import os
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

_INTERVAL_MS = {
    "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
    "30m": 1_800_000, "1h": 3_600_000, "2h": 7_200_000,
    "4h": 14_400_000, "6h": 21_600_000, "8h": 28_800_000,
    "12h": 43_200_000, "1d": 86_400_000,
}
_SOURCE = "TOOBIT_USDT_M_CONTRACT_KLINE_BASE_VOLUME"
_TABLE = "samer_toobit_contract_candle_history"


class ContractCandleHistoryError(RuntimeError):
    pass


def _db_path(db_path: str | None = None) -> str:
    path = db_path or os.getenv("SAMER_SQLITE_PATH", "/data/samer.db")
    if path == ":memory:":
        raise ContractCandleHistoryError("durable_contract_candle_storage_required")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return path


def _ensure_schema(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA busy_timeout=10000")
    db.execute(
        f"""CREATE TABLE IF NOT EXISTS {_TABLE} (
            symbol TEXT NOT NULL,
            interval TEXT NOT NULL,
            open_time_ms INTEGER NOT NULL,
            open TEXT NOT NULL,
            high TEXT NOT NULL,
            low TEXT NOT NULL,
            close TEXT NOT NULL,
            volume TEXT NOT NULL,
            source TEXT NOT NULL,
            updated_at_ms INTEGER NOT NULL,
            PRIMARY KEY(symbol, interval, open_time_ms)
        )"""
    )
    db.execute(
        f"""CREATE INDEX IF NOT EXISTS idx_toobit_contract_candle_lookup
        ON {_TABLE}(symbol, interval, open_time_ms)"""
    )


def _decimal(value: Any, field: str) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ContractCandleHistoryError(f"invalid_{field}") from None
    if not parsed.is_finite():
        raise ContractCandleHistoryError(f"invalid_{field}")
    return parsed


def persist_contract_candles(
    symbol: str,
    interval: str,
    candles: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    db_path: str | None = None,
    now_ms: int | None = None,
    retention_days: int = 90,
) -> dict[str, Any]:
    """Upsert only closed, aligned Toobit contract candles with their traded base volume."""
    canonical = str(symbol or "").strip().upper()
    if not canonical or interval not in _INTERVAL_MS:
        raise ContractCandleHistoryError("invalid_contract_candle_identity")
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or not 1 <= retention_days <= 365:
        raise ContractCandleHistoryError("invalid_contract_candle_retention")
    if not isinstance(candles, (list, tuple)):
        raise ContractCandleHistoryError("invalid_contract_candles")
    current_ms = now_ms if now_ms is not None else int(datetime.now(timezone.utc).timestamp() * 1000)
    if isinstance(current_ms, bool) or not isinstance(current_ms, int) or current_ms < 0:
        raise ContractCandleHistoryError("invalid_contract_candle_now")
    interval_ms = _INTERVAL_MS[interval]
    cutoff_ms = current_ms - retention_days * 86_400_000
    rows = []
    skipped = 0
    seen: set[int] = set()
    for candle in candles:
        try:
            if not isinstance(candle, dict):
                raise ContractCandleHistoryError("invalid_candle")
            stamp_raw = candle.get("time")
            if (
                isinstance(stamp_raw, bool) or not isinstance(stamp_raw, (int, float))
                or not math.isfinite(float(stamp_raw)) or not float(stamp_raw).is_integer()
            ):
                raise ContractCandleHistoryError("invalid_candle_time")
            stamp = int(stamp_raw)
            if stamp % interval_ms or stamp + interval_ms > current_ms or stamp < cutoff_ms or stamp in seen:
                skipped += 1
                continue
            seen.add(stamp)
            opened = _decimal(candle.get("open"), "open")
            high = _decimal(candle.get("high"), "high")
            low = _decimal(candle.get("low"), "low")
            close = _decimal(candle.get("close"), "close")
            volume = _decimal(candle.get("volume"), "volume")
            if (
                min(opened, high, low, close) <= 0 or volume < 0
                or high < max(opened, close, low) or low > min(opened, close, high)
            ):
                raise ContractCandleHistoryError("invalid_candle_ohlcv")
            rows.append((
                canonical, interval, stamp, format(opened, "f"), format(high, "f"),
                format(low, "f"), format(close, "f"), format(volume, "f"),
                _SOURCE, current_ms,
            ))
        except ContractCandleHistoryError:
            skipped += 1
            continue

    path = _db_path(db_path)
    with sqlite3.connect(path, timeout=10) as db:
        _ensure_schema(db)
        if rows:
            db.executemany(
                f"""INSERT OR REPLACE INTO {_TABLE}
                (symbol, interval, open_time_ms, open, high, low, close, volume, source, updated_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )
        db.execute(
            f"DELETE FROM {_TABLE} WHERE symbol=? AND interval=? AND open_time_ms<?",
            (canonical, interval, cutoff_ms),
        )
        count = db.execute(
            f"SELECT COUNT(*) FROM {_TABLE} WHERE symbol=? AND interval=?",
            (canonical, interval),
        ).fetchone()[0]
    return {
        "symbol": canonical, "interval": interval, "upserted": len(rows),
        "skipped": skipped, "stored_candles": int(count),
        "retention_days": retention_days, "source": _SOURCE,
    }


def load_contract_candle_history(
    symbol: str,
    interval: str = "15m",
    *,
    limit: int = 8640,
    db_path: str | None = None,
) -> list[dict[str, Any]]:
    canonical = str(symbol or "").strip().upper()
    if not canonical or interval not in _INTERVAL_MS or isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
        raise ContractCandleHistoryError("invalid_contract_candle_query")
    path = _db_path(db_path)
    with sqlite3.connect(path, timeout=10) as db:
        _ensure_schema(db)
        rows = db.execute(
            f"""SELECT open_time_ms, open, high, low, close, volume
            FROM {_TABLE} WHERE symbol=? AND interval=?
            ORDER BY open_time_ms DESC LIMIT ?""",
            (canonical, interval, limit),
        ).fetchall()
    rows.reverse()
    return [
        {"time": int(row[0]), "open": float(row[1]), "high": float(row[2]),
         "low": float(row[3]), "close": float(row[4]), "volume": float(row[5])}
        for row in rows
    ]


def contract_candle_history_count(
    symbol: str, interval: str = "15m", *, db_path: str | None = None
) -> int:
    canonical = str(symbol or "").strip().upper()
    if not canonical or interval not in _INTERVAL_MS:
        raise ContractCandleHistoryError("invalid_contract_candle_identity")
    path = _db_path(db_path)
    with sqlite3.connect(path, timeout=10) as db:
        _ensure_schema(db)
        row = db.execute(
            f"SELECT COUNT(*) FROM {_TABLE} WHERE symbol=? AND interval=?",
            (canonical, interval),
        ).fetchone()
    return int(row[0] if row else 0)


def contract_candle_history_counts(
    symbols: list[str] | tuple[str, ...], interval: str = "15m",
    *, db_path: str | None = None,
) -> dict[str, int]:
    """Read archive coverage for a symbol batch in bounded SQLite queries."""
    if interval not in _INTERVAL_MS or not isinstance(symbols, (list, tuple)):
        raise ContractCandleHistoryError("invalid_contract_candle_counts_query")
    canonical = sorted({
        str(symbol).strip().upper() for symbol in symbols
        if isinstance(symbol, str) and str(symbol).strip()
    })
    if any(not symbol or len(symbol) > 80 for symbol in canonical):
        raise ContractCandleHistoryError("invalid_contract_candle_counts_symbol")
    counts = {symbol: 0 for symbol in canonical}
    if not canonical:
        return counts
    path = _db_path(db_path)
    with sqlite3.connect(path, timeout=10) as db:
        _ensure_schema(db)
        # Keep well below SQLite's variable limit even as Toobit lists grow.
        for offset in range(0, len(canonical), 500):
            chunk = canonical[offset:offset + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = db.execute(
                "SELECT symbol, COUNT(*) FROM samer_toobit_contract_candle_history "
                f"WHERE interval=? AND symbol IN ({placeholders}) GROUP BY symbol",
                (interval, *chunk),
            ).fetchall()
            counts.update({str(symbol): int(count) for symbol, count in rows})
    return counts


def merge_contract_candle_history(
    stored: list[dict[str, Any]],
    exchange: list[dict[str, Any]],
    *,
    interval: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Merge durable and fresh exchange candles, then keep only the contiguous trailing suffix."""
    if interval not in _INTERVAL_MS or isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
        raise ContractCandleHistoryError("invalid_contract_candle_merge")
    merged: dict[int, dict[str, Any]] = {}
    for candle in stored if isinstance(stored, list) else []:
        if isinstance(candle, dict) and isinstance(candle.get("time"), int):
            merged[int(candle["time"])] = candle
    for candle in exchange if isinstance(exchange, list) else []:
        if isinstance(candle, dict) and isinstance(candle.get("time"), int):
            merged[int(candle["time"])] = candle
    interval_ms = _INTERVAL_MS[interval]
    contiguous: list[dict[str, Any]] = []
    for stamp in sorted(merged):
        candle = merged[stamp]
        if contiguous and stamp != int(contiguous[-1]["time"]) + interval_ms:
            contiguous = [candle]
        else:
            contiguous.append(candle)
    return contiguous[-limit:]
