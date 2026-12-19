"""Small SQLite persistence layer for paper state and web-push subscriptions.

The database is only durable across Railway deploys when SAMER_SQLITE_PATH points
inside an attached persistent volume (recommended: /data/samer.sqlite3).
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def database_path() -> Path | None:
    raw = os.getenv("SAMER_SQLITE_PATH", "").strip()
    return Path(raw) if raw else None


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
