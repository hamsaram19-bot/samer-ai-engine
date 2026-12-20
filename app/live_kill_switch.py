"""Durable fail-closed kill switch for future live-order execution.

This module never contacts the exchange and exposes no reset operation.
If persistent storage is missing or unreadable, live execution must be treated
as stopped.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
import sqlite3
from pathlib import Path


class KillSwitchUnavailable(RuntimeError):
    pass


class DurableLiveKillSwitch:
    def __init__(self, database_path: str | None = None) -> None:
        raw = database_path if database_path is not None else os.getenv("SAMER_SQLITE_PATH", "")
        if not isinstance(raw, str) or not raw.strip():
            raise KillSwitchUnavailable("persistent_storage_not_configured")
        self.database_path = Path(raw)
        try:
            self.database_path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS samer_live_kill_switch (
                        singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                        stopped INTEGER NOT NULL CHECK(stopped IN (0, 1)),
                        reason TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )"""
                )
                live_opt_in = os.getenv("SAMER_LIVE_TRADING_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
                initial_stopped = 0 if live_opt_in else 1
                initial_reason = "OPERATOR_ARMED_BY_ENV" if live_opt_in else "INITIAL_FAIL_CLOSED"
                conn.execute(
                    """INSERT OR IGNORE INTO samer_live_kill_switch
                       (singleton, stopped, reason, updated_at)
                       VALUES (1, ?, ?, ?)""",
                    (initial_stopped, initial_reason, self._now()),
                )
                # An explicit live opt-in arms only a never-started switch.
                # A durable emergency stop is never cleared by a process restart.
                if live_opt_in:
                    conn.execute(
                        """UPDATE samer_live_kill_switch
                           SET stopped=0, reason='OPERATOR_ARMED_BY_ENV', updated_at=?
                           WHERE singleton=1 AND reason='INITIAL_FAIL_CLOSED'""",
                        (self._now(),),
                    )
        except (OSError, sqlite3.Error) as exc:
            raise KillSwitchUnavailable("kill_switch_storage_unavailable") from exc

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.database_path), timeout=5)
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def status(self) -> dict[str, object]:
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT stopped, reason, updated_at FROM samer_live_kill_switch WHERE singleton=1"
                ).fetchone()
            if row is None:
                raise KillSwitchUnavailable("kill_switch_state_missing")
            return {"stopped": bool(row[0]), "reason": row[1], "updated_at": row[2]}
        except sqlite3.Error as exc:
            raise KillSwitchUnavailable("kill_switch_storage_unavailable") from exc

    def start(self, reason: str = "OPERATOR_ARMED") -> dict[str, object]:
        """Arm live execution after an authenticated operator action."""
        clean_reason = str(reason or "").strip()[:120] or "OPERATOR_ARMED"
        try:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """UPDATE samer_live_kill_switch
                       SET stopped=0, reason=?, updated_at=? WHERE singleton=1""",
                    (clean_reason, self._now()),
                )
                if conn.total_changes == 0:
                    raise KillSwitchUnavailable("kill_switch_state_missing")
                conn.commit()
        except (sqlite3.Error, OSError) as exc:
            raise KillSwitchUnavailable("kill_switch_storage_unavailable") from exc
        return self.status()

    def stop(self, reason: str = "MANUAL_EMERGENCY_STOP") -> dict[str, object]:
        clean_reason = str(reason or "").strip()[:120] or "MANUAL_EMERGENCY_STOP"
        try:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """UPDATE samer_live_kill_switch
                       SET stopped=1, reason=?, updated_at=? WHERE singleton=1""",
                    (clean_reason, self._now()),
                )
                if conn.total_changes == 0:
                    raise KillSwitchUnavailable("kill_switch_state_missing")
                conn.commit()
        except (sqlite3.Error, OSError) as exc:
            raise KillSwitchUnavailable("kill_switch_storage_unavailable") from exc
        return self.status()


def live_execution_must_be_blocked() -> bool:
    """Fail closed: unavailable state is always interpreted as stopped."""
    try:
        return bool(DurableLiveKillSwitch().status()["stopped"])
    except KillSwitchUnavailable:
        return True


def live_kill_switch_available() -> bool:
    try:
        DurableLiveKillSwitch().status()
        return True
    except KillSwitchUnavailable:
        return False
