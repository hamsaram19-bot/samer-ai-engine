"""Durable read-only Toobit mark-price candle history for research backtests."""
from __future__ import annotations

import math
import os
import re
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


class MarketCandleHistoryError(RuntimeError):
    pass


def market_history_coverage_symbols(symbols: list[str] | tuple[str, ...]) -> list[str]:
    """Keep the complete normalized scanner universe, including long contract bases."""
    if not isinstance(symbols, (list, tuple)):
        raise MarketCandleHistoryError("invalid_market_history_symbol_universe")
    return sorted({
        str(symbol).strip().upper()
        for symbol in symbols
        if isinstance(symbol, str)
        and re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", str(symbol).strip().upper())
    })


def _db_path(db_path: str | None = None) -> str:
    path = db_path or os.getenv("SAMER_SQLITE_PATH", "/data/samer.db")
    if path == ":memory:":
        raise MarketCandleHistoryError("durable_market_history_storage_required")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return path


def _ensure_schema(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA busy_timeout=10000")
    db.execute(
        """CREATE TABLE IF NOT EXISTS samer_market_candle_history (
            symbol TEXT NOT NULL,
            interval TEXT NOT NULL,
            open_time_ms INTEGER NOT NULL,
            open TEXT NOT NULL,
            high TEXT NOT NULL,
            low TEXT NOT NULL,
            close TEXT NOT NULL,
            volume TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'TOOBIT_MARK_PRICE',
            updated_at_ms INTEGER NOT NULL,
            PRIMARY KEY(symbol, interval, open_time_ms)
        )"""
    )
    db.execute(
        """CREATE INDEX IF NOT EXISTS idx_samer_market_candle_history_lookup
        ON samer_market_candle_history(symbol, interval, open_time_ms)"""
    )


def mark_market_history_backfill_attempted(
    symbol: str, fetch_limit: int, attempted: set[str]
) -> bool:
    """Mark a completed full-window fetch; 8,640 is exactly 90 days at 15m."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise MarketCandleHistoryError("invalid_market_history_symbol")
    if isinstance(fetch_limit, bool) or not isinstance(fetch_limit, int) or fetch_limit < 1:
        raise MarketCandleHistoryError("invalid_market_history_fetch_limit")
    if not isinstance(attempted, set):
        raise MarketCandleHistoryError("invalid_market_history_attempt_state")
    if fetch_limit != 8640:
        return False
    attempted.add(symbol.strip().upper())
    return True


def _finite_decimal(value: Any, field: str) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise MarketCandleHistoryError(f"invalid_{field}") from None
    if not parsed.is_finite():
        raise MarketCandleHistoryError(f"invalid_{field}")
    return parsed


def persist_market_candles(
    symbol: str,
    interval: str,
    candles: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    db_path: str | None = None,
    now_ms: int | None = None,
    retention_days: int = 90,
) -> dict[str, Any]:
    """Upsert only valid, closed, interval-aligned exchange candles."""
    canonical = str(symbol or "").strip().upper()
    if not canonical or interval not in _INTERVAL_MS:
        raise MarketCandleHistoryError("invalid_market_history_identity")
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or not 1 <= retention_days <= 365:
        raise MarketCandleHistoryError("invalid_market_history_retention")
    if not isinstance(candles, (list, tuple)):
        raise MarketCandleHistoryError("invalid_market_history_candles")
    current_ms = now_ms if now_ms is not None else int(datetime.now(timezone.utc).timestamp() * 1000)
    if isinstance(current_ms, bool) or not isinstance(current_ms, int) or current_ms < 0:
        raise MarketCandleHistoryError("invalid_market_history_now")
    interval_ms = _INTERVAL_MS[interval]
    cutoff_ms = current_ms - retention_days * 86_400_000
    updated_at_ms = current_ms
    rows = []
    skipped = 0
    seen: set[int] = set()
    for candle in candles:
        try:
            if not isinstance(candle, dict):
                raise MarketCandleHistoryError("invalid_candle")
            stamp_raw = candle.get("time")
            if (
                isinstance(stamp_raw, bool)
                or not isinstance(stamp_raw, (int, float))
                or not math.isfinite(float(stamp_raw))
                or not float(stamp_raw).is_integer()
            ):
                raise MarketCandleHistoryError("invalid_candle_time")
            stamp = int(stamp_raw)
            if stamp % interval_ms != 0 or stamp + interval_ms > current_ms or stamp < cutoff_ms:
                skipped += 1
                continue
            if stamp in seen:
                skipped += 1
                continue
            seen.add(stamp)
            opened = _finite_decimal(candle.get("open"), "open")
            high = _finite_decimal(candle.get("high"), "high")
            low = _finite_decimal(candle.get("low"), "low")
            close = _finite_decimal(candle.get("close"), "close")
            volume = _finite_decimal(candle.get("volume", "0"), "volume")
            if (
                min(opened, high, low, close) <= 0
                or volume < 0
                or high < max(opened, close, low)
                or low > min(opened, close, high)
            ):
                raise MarketCandleHistoryError("invalid_candle_ohlcv")
            rows.append((
                canonical, interval, stamp,
                format(opened, "f"), format(high, "f"),
                format(low, "f"), format(close, "f"),
                format(volume, "f"), "TOOBIT_MARK_PRICE", updated_at_ms,
            ))
        except MarketCandleHistoryError:
            skipped += 1
            continue

    path = _db_path(db_path)
    with sqlite3.connect(path, timeout=10) as db:
        _ensure_schema(db)
        if rows:
            db.executemany(
                """INSERT OR REPLACE INTO samer_market_candle_history
                (symbol, interval, open_time_ms, open, high, low, close, volume, source, updated_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )
        db.execute(
            "DELETE FROM samer_market_candle_history WHERE symbol=? AND interval=? AND open_time_ms<?",
            (canonical, interval, cutoff_ms),
        )
        count = db.execute(
            "SELECT COUNT(*) FROM samer_market_candle_history WHERE symbol=? AND interval=?",
            (canonical, interval),
        ).fetchone()[0]
    return {
        "symbol": canonical,
        "interval": interval,
        "upserted": len(rows),
        "skipped": skipped,
        "stored_candles": int(count),
        "retention_days": retention_days,
    }


def market_candle_history_count(
    symbol: str, interval: str = "15m", *, db_path: str | None = None
) -> int:
    canonical = str(symbol or "").strip().upper()
    if not canonical or interval not in _INTERVAL_MS:
        raise MarketCandleHistoryError("invalid_market_history_identity")
    path = _db_path(db_path)
    with sqlite3.connect(path, timeout=10) as db:
        _ensure_schema(db)
        row = db.execute(
            "SELECT COUNT(*) FROM samer_market_candle_history WHERE symbol=? AND interval=?",
            (canonical, interval),
        ).fetchone()
    return int(row[0] if row else 0)


def market_candle_history_counts(
    symbols: list[str] | tuple[str, ...], interval: str = "15m",
    *, db_path: str | None = None,
) -> dict[str, int]:
    """Read archive coverage for a symbol batch in bounded SQLite queries."""
    if interval not in _INTERVAL_MS or not isinstance(symbols, (list, tuple)):
        raise MarketCandleHistoryError("invalid_market_history_counts_query")
    canonical = sorted({
        str(symbol).strip().upper() for symbol in symbols
        if isinstance(symbol, str) and str(symbol).strip()
    })
    if any(not symbol or len(symbol) > 80 for symbol in canonical):
        raise MarketCandleHistoryError("invalid_market_history_counts_symbol")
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
                "SELECT symbol, COUNT(*) FROM samer_market_candle_history "
                f"WHERE interval=? AND symbol IN ({placeholders}) GROUP BY symbol",
                (interval, *chunk),
            ).fetchall()
            counts.update({str(symbol): int(count) for symbol, count in rows})
    return counts



def market_candle_history_coverage(
    symbols: list[str] | tuple[str, ...], interval: str = "15m",
    *, db_path: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Return durable per-symbol candle counts and actual time boundaries."""
    if interval not in _INTERVAL_MS or not isinstance(symbols, (list, tuple)):
        raise MarketCandleHistoryError("invalid_market_history_coverage_query")
    canonical = sorted({
        str(symbol).strip().upper() for symbol in symbols
        if isinstance(symbol, str) and str(symbol).strip()
    })
    if any(not symbol or len(symbol) > 80 for symbol in canonical):
        raise MarketCandleHistoryError("invalid_market_history_coverage_symbol")
    result: dict[str, dict[str, Any]] = {
        symbol: {
            "symbol": symbol, "interval": interval, "stored_candles": 0,
            "oldest_open_time_ms": None, "latest_open_time_ms": None,
            "source": "TOOBIT_FUTURES_MARK_PRICE",
        }
        for symbol in canonical
    }
    if not canonical:
        return result
    path = _db_path(db_path)
    with sqlite3.connect(path, timeout=10) as db:
        _ensure_schema(db)
        for offset in range(0, len(canonical), 500):
            chunk = canonical[offset:offset + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = db.execute(
                "SELECT symbol, COUNT(*), MIN(open_time_ms), MAX(open_time_ms), "
                "MAX(source) FROM samer_market_candle_history "
                f"WHERE interval=? AND symbol IN ({placeholders}) GROUP BY symbol",
                (interval, *chunk),
            ).fetchall()
            for symbol, count, oldest, latest, source in rows:
                result[str(symbol)] = {
                    "symbol": str(symbol), "interval": interval,
                    "stored_candles": int(count),
                    "oldest_open_time_ms": int(oldest) if oldest is not None else None,
                    "latest_open_time_ms": int(latest) if latest is not None else None,
                    "source": str(source or "TOOBIT_FUTURES_MARK_PRICE"),
                }
    return result


def load_market_candle_history(
    symbol: str,
    interval: str = "15m",
    *,
    limit: int = 8500,
    db_path: str | None = None,
) -> list[dict[str, Any]]:
    canonical = str(symbol or "").strip().upper()
    if (
        not canonical or interval not in _INTERVAL_MS
        or isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000
    ):
        raise MarketCandleHistoryError("invalid_market_history_query")
    path = _db_path(db_path)
    with sqlite3.connect(path, timeout=10) as db:
        _ensure_schema(db)
        rows = db.execute(
            """SELECT open_time_ms, open, high, low, close, volume
            FROM samer_market_candle_history
            WHERE symbol=? AND interval=?
            ORDER BY open_time_ms DESC LIMIT ?""",
            (canonical, interval, limit),
        ).fetchall()
    rows.reverse()
    return [
        {
            "time": int(row[0]),
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
            "volume": float(row[5]),
        }
        for row in rows
    ]


def merge_market_candle_history(
    stored: list[dict[str, Any]],
    exchange: list[dict[str, Any]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Merge durable candles with fresh exchange reads; exchange wins on duplicate timestamps."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
        raise MarketCandleHistoryError("invalid_market_history_merge_limit")
    merged: dict[int, dict[str, Any]] = {}
    for candle in stored if isinstance(stored, list) else []:
        if isinstance(candle, dict) and isinstance(candle.get("time"), int):
            merged[int(candle["time"])] = candle
    for candle in exchange if isinstance(exchange, list) else []:
        if isinstance(candle, dict) and isinstance(candle.get("time"), int):
            merged[int(candle["time"])] = candle
    return [merged[stamp] for stamp in sorted(merged)][-limit:]
