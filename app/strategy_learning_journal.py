"""Durable, versioned strategy signal and realized-outcome journal."""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _path() -> str:
    value = os.getenv("SAMER_SQLITE_PATH", "/data/samer.db")
    if value == ":memory:":
        raise RuntimeError("durable_strategy_journal_required")
    Path(value).parent.mkdir(parents=True, exist_ok=True)
    return value


def _connect(path: str | None = None):
    db = sqlite3.connect(path or _path(), timeout=10)
    db.execute("PRAGMA busy_timeout=10000")
    db.execute("""CREATE TABLE IF NOT EXISTS samer_strategy_journal (
        event_id TEXT PRIMARY KEY, event_type TEXT NOT NULL, symbol TEXT NOT NULL,
        side TEXT, strategy_id TEXT NOT NULL, strategy_version TEXT NOT NULL,
        regime TEXT, setup_score REAL, observed_at TEXT NOT NULL,
        outcome_net_pnl REAL, outcome_status TEXT NOT NULL,
        outcome_at TEXT, payload_json TEXT NOT NULL
    )""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(samer_strategy_journal)")}
    if "outcome_at" not in columns:
        db.execute("ALTER TABLE samer_strategy_journal ADD COLUMN outcome_at TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS samer_strategy_journal_group_idx ON samer_strategy_journal(strategy_id,regime,symbol,side,event_type)")
    return db


def record_strategy_signal(
    *, event_id: str, symbol: str, side: str, strategy_id: str,
    strategy_version: str, regime: str, setup_score: float,
    payload: dict[str, Any] | None = None, path: str | None = None,
) -> bool:
    if not all(isinstance(x, str) and x.strip() for x in (event_id, symbol, side, strategy_id, strategy_version, regime)):
        raise ValueError("invalid_strategy_signal_identity")
    score = float(setup_score)
    if not 0 <= score <= 1:
        raise ValueError("invalid_strategy_setup_score")
    encoded = json.dumps(payload or {}, sort_keys=True, separators=(",", ":"), allow_nan=False)
    with _connect(path) as db:
        cur = db.execute(
            """INSERT OR IGNORE INTO samer_strategy_journal
               (event_id,event_type,symbol,side,strategy_id,strategy_version,regime,setup_score,
                observed_at,outcome_status,payload_json)
               VALUES(?,?,?,?,?,?,?,?,?,'PENDING',?)""",
            (event_id, "SIGNAL", symbol, side, strategy_id, strategy_version, regime, score,
             datetime.now(timezone.utc).isoformat(), encoded),
        )
        return cur.rowcount == 1


def record_strategy_outcome(
    *, event_id: str, net_pnl: float, outcome_status: str = "CLOSED",
    path: str | None = None,
) -> bool:
    pnl = float(net_pnl)
    if not __import__("math").isfinite(pnl) or outcome_status not in {"CLOSED", "PARTIAL", "CANCELED"}:
        raise ValueError("invalid_strategy_outcome")
    with _connect(path) as db:
        cur = db.execute(
            """UPDATE samer_strategy_journal SET event_type='OUTCOME',
               outcome_net_pnl=?,outcome_status=?,outcome_at=?
               WHERE event_id=? AND event_type IN ('SIGNAL','OUTCOME')""",
            (pnl, outcome_status, datetime.now(timezone.utc).isoformat(), event_id),
        )
        return cur.rowcount == 1



def record_exactly_attributed_strategy_outcome(
    db: sqlite3.Connection, *, event_id: str, net_pnl: float,
    outcome_status: str, verified_entry_order_id: str,
    recorded_at: str | None = None,
) -> bool:
    """Restore a quarantined outcome only after exact Toobit entry-order proof.

    Callers must establish a unique SAMER ledger match for verified_entry_order_id
    before invoking this helper. Generic outcome updates intentionally cannot
    revive LEGACY_UNVERIFIED rows.
    """
    if not isinstance(db, sqlite3.Connection):
        raise ValueError("strategy_journal_connection_required")
    if not isinstance(event_id, str) or not event_id.strip():
        raise ValueError("invalid_strategy_event_id")
    if not isinstance(verified_entry_order_id, str) or not verified_entry_order_id.strip():
        raise ValueError("verified_toobit_entry_order_id_required")
    pnl = float(net_pnl)
    if not __import__("math").isfinite(pnl) or outcome_status not in {"CLOSED", "PARTIAL", "CANCELED"}:
        raise ValueError("invalid_strategy_outcome")
    stamp = recorded_at or datetime.now(timezone.utc).isoformat()
    cur = db.execute(
        """UPDATE samer_strategy_journal SET event_type='OUTCOME',
           outcome_net_pnl=?,outcome_status=?,outcome_at=?
           WHERE event_id=? AND (
               event_type IN ('SIGNAL','OUTCOME')
               OR (event_type='LEGACY_UNVERIFIED' AND outcome_status='LEGACY_UNVERIFIED')
           )""",
        (pnl, outcome_status, stamp, event_id),
    )
    return cur.rowcount == 1


def mark_strategy_signal_status(
    *, event_id: str, status: str, path: str | None = None,
) -> bool:
    if status not in {"NOT_EXECUTED", "FILTERED", "REJECTED"}:
        raise ValueError("invalid_non_execution_status")
    with _connect(path) as db:
        cur = db.execute(
            """UPDATE samer_strategy_journal SET outcome_status=?
               WHERE event_id=? AND event_type='SIGNAL' AND outcome_status='PENDING'""",
            (status, event_id),
        )
        return cur.rowcount == 1


def strategy_performance_summary(*, path: str | None = None) -> dict[str, Any]:
    with _connect(path) as db:
        rows = db.execute(
            """SELECT strategy_id,regime,symbol,side,COUNT(*),
               SUM(CASE WHEN outcome_net_pnl>0 THEN 1 ELSE 0 END),
               SUM(outcome_net_pnl),
               AVG(outcome_net_pnl),
               SUM(CASE WHEN outcome_net_pnl>0 THEN outcome_net_pnl ELSE 0 END),
               SUM(CASE WHEN outcome_net_pnl<0 THEN -outcome_net_pnl ELSE 0 END)
               FROM samer_strategy_journal
               WHERE event_type='OUTCOME' AND outcome_status='CLOSED'
               GROUP BY strategy_id,regime,symbol,side
               ORDER BY strategy_id,regime,symbol,side"""
        ).fetchall()
        pending = db.execute(
            "SELECT COUNT(*) FROM samer_strategy_journal WHERE event_type='SIGNAL' AND outcome_status='PENDING'"
        ).fetchone()[0]
        partial = db.execute(
            "SELECT COUNT(*) FROM samer_strategy_journal WHERE event_type='OUTCOME' AND outcome_status='PARTIAL'"
        ).fetchone()[0]
        not_executed = db.execute(
            "SELECT COUNT(*) FROM samer_strategy_journal WHERE event_type='SIGNAL' AND outcome_status IN ('NOT_EXECUTED','FILTERED','REJECTED')"
        ).fetchone()[0]
        legacy_unverified = db.execute(
            "SELECT COUNT(*) FROM samer_strategy_journal WHERE event_type='LEGACY_UNVERIFIED' AND outcome_status='LEGACY_UNVERIFIED'"
        ).fetchone()[0]
    groups = []
    for row in rows:
        trades, wins = row[4], row[5]
        gross_profit = row[8] or 0
        gross_loss = row[9] or 0
        groups.append({
            "strategy_id": row[0], "regime": row[1], "symbol": row[2], "side": row[3],
            "closed_trades": trades, "wins": wins,
            "win_rate_pct": round(wins / trades * 100, 2) if trades else None,
            "realized_pnl_after_fees_ex_funding": row[6],
            "expectancy_realized_pnl_after_fees_ex_funding": row[7],
            "profit_factor": round(gross_profit / gross_loss, 4) if gross_loss else None,
            "sample_status": "SCREENING_ONLY" if trades < 30 else "LARGER_SAMPLE_REQUIRES_OOS_VALIDATION",
        })
    return {
        "mode": "REALIZED_OUTCOME_JOURNAL",
        "groups": groups,
        "pending_signals": pending,
        "partial_outcomes": partial,
        "legacy_unverified_outcomes": legacy_unverified,
        "not_executed_signals": not_executed,
        "live_attribution": "EXACT_TOOBIT_ENTRY_ORDER_ID_MATCH_ONLY",
        "pnl_scope": "TOOBIT_REALIZED_PNL_AFTER_TRADING_FEES_FUNDING_UNATTRIBUTED",
        "funding_attribution": "NOT_LINKED_TO_INDIVIDUAL_POSITIONS",
        "learning_mode": "OBSERVATION_ONLY_NO_AUTOMATIC_LIVE_PARAMETER_PROMOTION",
    }
