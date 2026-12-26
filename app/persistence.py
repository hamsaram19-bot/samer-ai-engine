"""Small SQLite persistence layer for paper state and web-push subscriptions.

The database is only durable across Railway deploys when SAMER_SQLITE_PATH points
inside an attached persistent volume (recommended: /data/samer.sqlite3).
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def database_path() -> Path | None:
    raw = os.getenv("SAMER_SQLITE_PATH", "").strip()
    if raw:
        return Path(raw)
    # Railway injects this only when a volume is attached. Keep local/dev
    # environments opt-in, but default production storage to that durable mount.
    volume_mount = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
    return Path(volume_mount) / "samer.sqlite3" if volume_mount else None


def _connect() -> sqlite3.Connection | None:
    path = database_path()
    if path is None:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS paper_state (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            schema_version INTEGER NOT NULL,
            payload TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS push_subscriptions (
            endpoint TEXT PRIMARY KEY,
            subscription_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )"""
    )
    return conn


def verify_volume_round_trip() -> dict[str, bool]:
    """Probe the configured storage directory using an isolated temporary SQLite file.

    This never opens or changes the application database or trading state.
    The probe file is removed before returning.
    """
    path = database_path()
    if path is None:
        return {"configured": False, "writable": False, "round_trip": False, "cleaned": True}

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, probe_path = tempfile.mkstemp(prefix=".samer-volume-check-", suffix=".sqlite3", dir=str(path.parent))
    os.close(fd)
    nonce = uuid.uuid4().hex
    round_trip = False
    try:
        with sqlite3.connect(probe_path, timeout=5) as conn:
            conn.execute("CREATE TABLE probe (value TEXT NOT NULL)")
            conn.execute("INSERT INTO probe(value) VALUES (?)", (nonce,))
            conn.commit()
        with sqlite3.connect(probe_path, timeout=5) as conn:
            row = conn.execute("SELECT value FROM probe").fetchone()
            round_trip = row is not None and row[0] == nonce
    finally:
        for suffix in ("", "-journal", "-wal", "-shm"):
            try:
                os.unlink(probe_path + suffix)
            except FileNotFoundError:
                pass

    cleaned = not os.path.exists(probe_path)
    return {"configured": True, "writable": True, "round_trip": round_trip, "cleaned": cleaned}


def _volume_restart_marker_path() -> Path | None:
    configured = database_path()
    return configured.parent / ".samer-volume-restart-marker.json" if configured else None


def create_volume_restart_marker() -> str:
    """Create one isolated marker file for a controlled volume restart check."""
    path = _volume_restart_marker_path()
    if path is None:
        raise RuntimeError("persistent_sqlite_storage_not_configured")
    path.parent.mkdir(parents=True, exist_ok=True)
    marker_id = uuid.uuid4().hex
    payload = json.dumps({
        "marker_id": marker_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }, separators=(",", ":"))
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    return marker_id


def verify_volume_restart_marker(marker_id: str | None = None) -> bool:
    """Verify the fixed diagnostic marker; optionally match its unguessable ID."""
    path = _volume_restart_marker_path()
    if path is None or not path.is_file():
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    stored_id = payload.get("marker_id")
    if not isinstance(stored_id, str) or len(stored_id) != 32:
        return False
    try:
        int(stored_id, 16)
    except ValueError:
        return False
    return marker_id is None or stored_id == marker_id


def cleanup_volume_restart_marker(marker_id: str | None = None) -> bool:
    """Remove only the fixed diagnostic marker, optionally matching its ID."""
    path = _volume_restart_marker_path()
    if path is None or not verify_volume_restart_marker(marker_id):
        return False
    path.unlink()
    return not path.exists()

def sqlite_enabled() -> bool:
    return database_path() is not None


def load_paper_state() -> dict[str, Any] | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT schema_version, payload FROM paper_state WHERE singleton = 1"
        ).fetchone()
        if row is None:
            return None
        if row[0] != 1:
            raise ValueError("unsupported_sqlite_state_schema")
        payload = json.loads(row[1])
        if not isinstance(payload, dict):
            raise ValueError("sqlite_state_not_object")
        return payload
    finally:
        conn.close()


def save_paper_state(payload: dict[str, Any]) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        with conn:
            conn.execute(
                """INSERT INTO paper_state(singleton, schema_version, payload, updated_at)
                   VALUES(1, 1, ?, ?)
                   ON CONFLICT(singleton) DO UPDATE SET
                     schema_version=excluded.schema_version,
                     payload=excluded.payload,
                     updated_at=excluded.updated_at""",
                (encoded, datetime.now(timezone.utc).isoformat()),
            )
    finally:
        conn.close()



def _validated_oi_history(history: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Validate the bounded public OI history before it is stored or restored."""
    if not isinstance(history, dict) or len(history) > 1200:
        raise ValueError("invalid_oi_history")
    clean: dict[str, list[dict[str, Any]]] = {}
    for symbol, samples in history.items():
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", symbol):
            raise ValueError("invalid_oi_history_symbol")
        if not isinstance(samples, list) or len(samples) > 24:
            raise ValueError("invalid_oi_history_samples")
        validated = []
        previous_time = 0
        for sample in samples:
            if not isinstance(sample, dict):
                raise ValueError("invalid_oi_history_sample")
            stamp = sample.get("time_ms")
            oi = sample.get("open_interest")
            price = sample.get("price")
            if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp <= previous_time:
                raise ValueError("invalid_oi_history_timestamp")
            if isinstance(oi, bool) or not isinstance(oi, (int, float)) or not math.isfinite(float(oi)) or oi <= 0:
                raise ValueError("invalid_oi_history_open_interest")
            if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(float(price)) or price <= 0:
                raise ValueError("invalid_oi_history_price")
            validated.append({
                "time_ms": stamp,
                "open_interest": float(oi),
                "price": float(price),
            })
            previous_time = stamp
        if validated:
            clean[symbol] = validated
    return clean


def load_oi_history() -> dict[str, list[dict[str, Any]]]:
    """Restore only public OI samples; never restore the paper or live order ledger."""
    conn = _connect()
    if conn is None:
        return {}
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='samer_oi_history'"
        ).fetchone()
        if not exists:
            return {}
        rows = conn.execute(
            "SELECT symbol, samples_json FROM samer_oi_history ORDER BY symbol"
        ).fetchall()
        history: dict[str, list[dict[str, Any]]] = {}
        for symbol, encoded in rows:
            try:
                samples = json.loads(encoded)
                validated = _validated_oi_history({str(symbol): samples})
                if validated:
                    history.update(validated)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
        if len(history) > 1200:
            history = dict(list(history.items())[-1200:])
        return history
    finally:
        conn.close()


def save_oi_history(
    history: dict[str, Any], *, symbols: list[str] | None = None
) -> int:
    """Persist only public OI samples in their own table, separate from trading state."""
    validated = _validated_oi_history(history)
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS samer_oi_history (
                    symbol TEXT PRIMARY KEY,
                    samples_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )"""
            )
            selected = sorted(set(symbols)) if symbols is not None else sorted(validated)
            for symbol in selected:
                if symbol not in validated:
                    continue
                encoded = json.dumps(
                    validated[symbol], ensure_ascii=False, allow_nan=False,
                    separators=(",", ":"),
                )
                conn.execute(
                    """INSERT INTO samer_oi_history(symbol, samples_json, updated_at)
                       VALUES(?, ?, ?)
                       ON CONFLICT(symbol) DO UPDATE SET
                         samples_json=excluded.samples_json,
                         updated_at=excluded.updated_at""",
                    (symbol, encoded, datetime.now(timezone.utc).isoformat()),
                )
            # The supplied history is the complete bounded in-memory state;
            # remove rows for symbols evicted by the 1,200-symbol cap.
            current_symbols = set(validated)
            stored_symbols = {
                row[0] for row in conn.execute("SELECT symbol FROM samer_oi_history")
            }
            for stale_symbol in stored_symbols - current_symbols:
                conn.execute(
                    "DELETE FROM samer_oi_history WHERE symbol=?",
                    (stale_symbol,),
                )
        return len([symbol for symbol in selected if symbol in validated])
    finally:
        conn.close()



def save_adaptive_shadow_summary(summary: dict[str, Any], observed_at: str, max_rows: int = 500) -> bool:
    """Persist aggregate-only shadow outcomes; never store symbols, prices, or position IDs."""
    if not isinstance(summary, dict) or not isinstance(observed_at, str) or not observed_at.strip():
        raise ValueError("invalid_adaptive_shadow_summary")
    fields = ("positions_evaluated", "hold_count", "update_protection_count",
              "close_and_reevaluate_count", "exchange_mutations")
    values = []
    for field in fields:
        value = summary.get(field)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError("invalid_adaptive_shadow_summary")
        values.append(value)
    if values[-1] != 0 or values[1] + values[2] + values[3] > values[0]:
        raise ValueError("invalid_adaptive_shadow_summary")
    if not isinstance(max_rows, int) or isinstance(max_rows, bool) or not 1 <= max_rows <= 5000:
        raise ValueError("invalid_adaptive_shadow_retention")
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS adaptive_shadow_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    observed_at TEXT NOT NULL,
                    positions_evaluated INTEGER NOT NULL,
                    hold_count INTEGER NOT NULL,
                    update_protection_count INTEGER NOT NULL,
                    close_and_reevaluate_count INTEGER NOT NULL,
                    exchange_mutations INTEGER NOT NULL CHECK(exchange_mutations = 0)
                )"""
            )
            conn.execute(
                """INSERT INTO adaptive_shadow_history(
                    observed_at, positions_evaluated, hold_count,
                    update_protection_count, close_and_reevaluate_count, exchange_mutations
                ) VALUES (?, ?, ?, ?, ?, 0)""",
                (observed_at, *values[:4]),
            )
            conn.execute(
                """DELETE FROM adaptive_shadow_history WHERE id NOT IN (
                    SELECT id FROM adaptive_shadow_history ORDER BY id DESC LIMIT ?
                )""",
                (max_rows,),
            )
        return True
    finally:
        conn.close()


def list_adaptive_shadow_summaries(limit: int = 100) -> list[dict[str, Any]]:
    """Read aggregate-only shadow history, newest first."""
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
        raise ValueError("invalid_adaptive_shadow_history_limit")
    conn = _connect()
    if conn is None:
        return []
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS adaptive_shadow_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                observed_at TEXT NOT NULL,
                positions_evaluated INTEGER NOT NULL,
                hold_count INTEGER NOT NULL,
                update_protection_count INTEGER NOT NULL,
                close_and_reevaluate_count INTEGER NOT NULL,
                exchange_mutations INTEGER NOT NULL CHECK(exchange_mutations = 0)
            )"""
        )
        rows = conn.execute(
            """SELECT observed_at, positions_evaluated, hold_count,
                      update_protection_count, close_and_reevaluate_count, exchange_mutations
               FROM adaptive_shadow_history ORDER BY id DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        keys = ("observed_at", "positions_evaluated", "hold_count",
                "update_protection_count", "close_and_reevaluate_count", "exchange_mutations")
        return [dict(zip(keys, row)) for row in rows]
    finally:
        conn.close()


def save_push_subscription(subscription: dict[str, Any], max_subscriptions: int = 20) -> int:
    endpoint = subscription.get("endpoint")
    keys = subscription.get("keys")
    if not isinstance(endpoint, str) or not endpoint.startswith("https://") or len(endpoint) > 2048:
        raise ValueError("invalid_push_endpoint")
    if not isinstance(keys, dict):
        raise ValueError("invalid_push_keys")
    if not all(isinstance(keys.get(k), str) and 8 <= len(keys[k]) <= 512 for k in ("p256dh", "auth")):
        raise ValueError("invalid_push_keys")
    conn = _connect()
    if conn is None:
        raise RuntimeError("persistent_sqlite_storage_not_configured")
    try:
        encoded = json.dumps(
            {"endpoint": endpoint, "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]}},
            separators=(",", ":"),
        )
        with conn:
            count = conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0]
            exists = conn.execute(
                "SELECT 1 FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
            ).fetchone()
            if not exists and count >= max_subscriptions:
                raise ValueError("push_subscription_limit_reached")
            conn.execute(
                """INSERT INTO push_subscriptions(endpoint, subscription_json, created_at)
                   VALUES(?, ?, ?)
                   ON CONFLICT(endpoint) DO UPDATE SET subscription_json=excluded.subscription_json""",
                (endpoint, encoded, datetime.now(timezone.utc).isoformat()),
            )
            return conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0]
    finally:
        conn.close()


def list_push_subscriptions() -> list[dict[str, Any]]:
    conn = _connect()
    if conn is None:
        return []
    try:
        rows = conn.execute("SELECT subscription_json FROM push_subscriptions").fetchall()
        return [json.loads(row[0]) for row in rows]
    finally:
        conn.close()


def delete_push_subscription(endpoint: str) -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn:
            cursor = conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
            return cursor.rowcount > 0
    finally:
        conn.close()


def push_is_configured() -> bool:
    return bool(
        database_path()
        and os.getenv("VAPID_PUBLIC_KEY", "").strip()
        and os.getenv("VAPID_PRIVATE_KEY_PEM", "").strip()
        and os.getenv("VAPID_SUBJECT", "").strip()
    )


def _private_key_file() -> str:
    path = database_path()
    if path is None:
        raise RuntimeError("persistent_sqlite_storage_not_configured")
    key_path = path.parent / "vapid_private.pem"
    pem = os.getenv("VAPID_PRIVATE_KEY_PEM", "")
    if not pem:
        raise RuntimeError("vapid_private_key_missing")
    if not key_path.exists() or key_path.read_text(encoding="utf-8") != pem:
        key_path.write_text(pem, encoding="utf-8")
        try:
            key_path.chmod(0o600)
        except OSError:
            pass
    return str(key_path)


async def send_web_push(payload: dict[str, str]) -> dict[str, int]:
    if not push_is_configured():
        return {"sent": 0, "expired": 0, "failed": 0}
    import asyncio
    from pywebpush import WebPushException, webpush

    subscriptions = list_push_subscriptions()
    if not subscriptions:
        return {"sent": 0, "expired": 0, "failed": 0}
    key_file = _private_key_file()
    claims = {"sub": os.environ["VAPID_SUBJECT"].strip()}
    encoded_payload = json.dumps(payload, ensure_ascii=False)
    counts = {"sent": 0, "expired": 0, "failed": 0}

    async def deliver(subscription: dict[str, Any]) -> tuple[str, str | None]:
        try:
            await asyncio.to_thread(
                webpush,
                subscription_info=subscription,
                data=encoded_payload,
                vapid_private_key=key_file,
                vapid_claims=claims,
                ttl=3600,
            )
            return ("sent", None)
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (404, 410):
                return ("expired", subscription.get("endpoint"))
            return ("failed", None)
        except Exception:
            return ("failed", None)

    results = await asyncio.gather(*(deliver(item) for item in subscriptions))
    for status, endpoint in results:
        counts[status] += 1
        if endpoint:
            delete_push_subscription(endpoint)
    return counts


def inspect_paper_state_storage() -> dict[str, Any]:
    """Read-only aggregate inspection of the persisted paper ledger; never returns trade data."""
    path = database_path()
    result: dict[str, Any] = {
        "sqlite_configured": path is not None,
        "record_exists": False,
        "schema_valid": False,
        "updated_at": None,
        "open_positions": None,
        "closed_trades": None,
        "events": None,
    }
    if path is None:
        return result
    conn = _connect()
    if conn is None:
        return result
    try:
        row = conn.execute(
            "SELECT schema_version, payload, updated_at FROM paper_state WHERE singleton = 1"
        ).fetchone()
        if row is None:
            return result
        result["record_exists"] = True
        result["updated_at"] = row[2]
        if row[0] != 1:
            return result
        payload = json.loads(row[1])
        if not isinstance(payload, dict):
            return result
        required = {"positions", "trades", "events", "balance", "equity", "initial_balance"}
        if not required.issubset(payload):
            return result
        if not all(isinstance(payload.get(key), dict if key == "positions" else list if key in ("trades", "events") else (int, float)) for key in required):
            return result
        result["schema_valid"] = True
        result["open_positions"] = len(payload["positions"])
        result["closed_trades"] = len(payload["trades"])
        result["events"] = len(payload["events"])
        return result
    finally:
        conn.close()



def inspect_storage_footprint() -> dict[str, Any]:
    """Return a read-only inventory of SQLite storage and known auxiliary files.

    Does not create directories, run migrations, checkpoint WAL, vacuum, or delete files.
    """
    path = database_path()
    if path is None:
        return {"configured": False, "database": None, "sidecars": [], "auxiliary": [],
                "sqlite": {"readable": False, "error": "storage_not_configured"},
                "totals": {"database_and_sidecars_bytes": 0, "auxiliary_bytes": 0,
                           "diagnostic_probe_files": 0},
                "cleanup_performed": False}

    def file_entry(candidate: Path, label: str) -> dict[str, Any] | None:
        try:
            stat = candidate.stat()
        except FileNotFoundError:
            return None
        except OSError:
            return {"name": label, "readable": False, "size_bytes": None}
        if not candidate.is_file():
            return None
        return {"name": label, "readable": True, "size_bytes": stat.st_size}

    database = file_entry(path, path.name)
    sidecars = [
        item for suffix in ("-wal", "-shm", "-journal")
        if (item := file_entry(Path(str(path) + suffix), path.name + suffix)) is not None
    ]
    auxiliary: list[dict[str, Any]] = []
    for name in ("vapid_private.pem", ".samer-volume-restart-marker.json"):
        item = file_entry(path.parent / name, name)
        if item is not None:
            auxiliary.append(item)
    # Probe files are diagnostic leftovers only; inventory them but never auto-delete.
    try:
        probes = sorted(path.parent.glob(".samer-volume-check-*"))
    except OSError:
        probes = []
    for probe in probes[:100]:
        item = file_entry(probe, probe.name)
        if item is not None:
            auxiliary.append(item)

    sqlite_info: dict[str, Any] = {
        "readable": False, "page_size_bytes": None, "page_count": None,
        "freelist_pages": None, "database_pages_bytes": None,
        "freelist_bytes": None, "tables": [], "dbstat_available": False,
    }
    if path.is_file():
        conn = None
        try:
            conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
            conn.execute("PRAGMA query_only=ON")
            page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
            page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
            freelist_pages = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
            sqlite_info.update({
                "readable": True, "page_size_bytes": page_size,
                "page_count": page_count, "freelist_pages": freelist_pages,
                "database_pages_bytes": page_size * page_count,
                "freelist_bytes": page_size * freelist_pages,
            })
            try:
                rows = conn.execute(
                    "SELECT name, SUM(pgsize) AS bytes FROM dbstat "
                    "GROUP BY name ORDER BY bytes DESC LIMIT 25"
                ).fetchall()
                sqlite_info["dbstat_available"] = True
                sqlite_info["tables"] = [
                    {"name": str(name), "size_bytes": int(size or 0)}
                    for name, size in rows if isinstance(name, str)
                ]
            except sqlite3.Error:
                # dbstat is optional; the page and file totals remain useful.
                pass
        except (sqlite3.Error, OSError) as exc:
            sqlite_info["error"] = type(exc).__name__
        finally:
            if conn is not None:
                conn.close()

    return {
        "configured": True,
        "database": database,
        "sidecars": sidecars,
        "auxiliary": auxiliary,
        "totals": {
            "database_and_sidecars_bytes": sum(
                item["size_bytes"] for item in [database, *sidecars]
                if item is not None and isinstance(item.get("size_bytes"), int)
            ),
            "auxiliary_bytes": sum(
                item["size_bytes"] for item in auxiliary
                if isinstance(item.get("size_bytes"), int)
            ),
            "diagnostic_probe_files": sum(
                1 for item in auxiliary if item["name"].startswith(".samer-volume-check-")
            ),
        },
        "sqlite": sqlite_info,
        "cleanup_performed": False,
    }
