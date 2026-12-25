"""Durable, isolated Spot portfolio risk state.

This module never submits orders. It records timestamped equity/exposure snapshots
and returns a sizing multiplier or a fail-closed entry decision. Futures state is
never read or written.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable


class SpotRiskStateError(RuntimeError):
    pass


def _decimal(value: Any, field: str, *, allow_zero: bool = True) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise SpotRiskStateError(f"invalid_{field}") from None
    if not result.is_finite() or (result < 0 if allow_zero else result <= 0):
        raise SpotRiskStateError(f"invalid_{field}")
    return result


def _utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        stamp = value
    else:
        try:
            stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            raise SpotRiskStateError("invalid_snapshot_timestamp") from None
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise SpotRiskStateError("timezone_aware_timestamp_required")
    return stamp.astimezone(timezone.utc)


class SQLiteSpotRiskState:
    """SQLite-backed daily/peak drawdown and correlated concentration guard."""

    def __init__(self, path: str | Path, *, portfolio_id: str = "TOOBIT_SPOT"):
        self.path = str(path)
        self.portfolio_id = str(portfolio_id).strip()
        if not self.portfolio_id or len(self.portfolio_id) > 64:
            raise SpotRiskStateError("invalid_portfolio_id")
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS samer_spot_risk_state (
                    portfolio_id TEXT PRIMARY KEY,
                    snapshot_at TEXT NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    equity TEXT NOT NULL,
                    day_key TEXT NOT NULL,
                    day_start_equity TEXT NOT NULL,
                    high_water_equity TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS samer_spot_risk_snapshot_ids (
                    portfolio_id TEXT NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    PRIMARY KEY (portfolio_id, snapshot_id)
                );
                CREATE TABLE IF NOT EXISTS samer_spot_risk_exposure (
                    portfolio_id TEXT NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    cluster TEXT NOT NULL,
                    notional_quote TEXT NOT NULL,
                    PRIMARY KEY (portfolio_id, snapshot_id, symbol)
                );
                CREATE INDEX IF NOT EXISTS idx_samer_spot_risk_exposure_snapshot
                    ON samer_spot_risk_exposure(portfolio_id, snapshot_id);
            """)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=10000")
        db.execute("PRAGMA journal_mode=WAL")
        return db

    def record_snapshot(
        self, *, snapshot_id: str, timestamp: Any, equity: Any,
        exposures: Iterable[dict[str, Any]],
    ) -> dict[str, Any]:
        sid = str(snapshot_id).strip()
        if not sid or len(sid) > 128:
            raise SpotRiskStateError("invalid_snapshot_id")
        stamp = _utc(timestamp)
        equity_value = _decimal(equity, "equity", allow_zero=False)
        day_key = stamp.date().isoformat()
        normalized: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        for row in exposures:
            if not isinstance(row, dict):
                raise SpotRiskStateError("invalid_exposure_record")
            symbol = str(row.get("symbol", "")).upper().strip()
            cluster = str(row.get("cluster", "")).upper().strip()
            notional = _decimal(row.get("notional_quote"), "exposure_notional")
            if not symbol or not cluster or symbol in seen:
                raise SpotRiskStateError("invalid_or_duplicate_exposure_symbol")
            seen.add(symbol)
            normalized.append((symbol, cluster, str(notional)))

        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                old = db.execute(
                    "SELECT * FROM samer_spot_risk_state WHERE portfolio_id=?",
                    (self.portfolio_id,),
                ).fetchone()
                if old and stamp <= _utc(old["snapshot_at"]):
                    raise SpotRiskStateError("stale_or_duplicate_risk_snapshot")
                if db.execute(
                    "SELECT 1 FROM samer_spot_risk_snapshot_ids WHERE portfolio_id=? AND snapshot_id=?",
                    (self.portfolio_id, sid),
                ).fetchone():
                    raise SpotRiskStateError("duplicate_snapshot_id")
                db.execute(
                    "INSERT INTO samer_spot_risk_snapshot_ids(portfolio_id,snapshot_id) VALUES (?,?)",
                    (self.portfolio_id, sid),
                )
                if old and old["day_key"] == day_key:
                    day_start = _decimal(old["day_start_equity"], "day_start_equity", allow_zero=False)
                else:
                    day_start = equity_value
                high_water = max(
                    equity_value,
                    _decimal(old["high_water_equity"], "high_water_equity", allow_zero=False)
                    if old else equity_value,
                )
                db.execute(
                    """INSERT INTO samer_spot_risk_state
                    (portfolio_id,snapshot_at,snapshot_id,equity,day_key,day_start_equity,high_water_equity)
                    VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(portfolio_id) DO UPDATE SET
                    snapshot_at=excluded.snapshot_at,snapshot_id=excluded.snapshot_id,
                    equity=excluded.equity,day_key=excluded.day_key,
                    day_start_equity=excluded.day_start_equity,
                    high_water_equity=excluded.high_water_equity""",
                    (self.portfolio_id, stamp.isoformat(), sid, str(equity_value),
                     day_key, str(day_start), str(high_water)),
                )
                db.execute(
                    "DELETE FROM samer_spot_risk_exposure WHERE portfolio_id=?",
                    (self.portfolio_id,),
                )
                db.executemany(
                    """INSERT INTO samer_spot_risk_exposure
                    (portfolio_id,snapshot_id,symbol,cluster,notional_quote)
                    VALUES (?,?,?,?,?)""",
                    [(self.portfolio_id, sid, symbol, cluster, amount)
                     for symbol, cluster, amount in normalized],
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
        return {"recorded": True, "portfolio_id": self.portfolio_id,
                "snapshot_id": sid, "timestamp": stamp.isoformat(),
                "equity": str(equity_value), "exposure_symbols": len(normalized)}

    def evaluate(
        self, *, daily_drawdown_soft_pct: Any = "3",
        daily_drawdown_hard_pct: Any = "5",
        peak_drawdown_soft_pct: Any = "8",
        peak_drawdown_hard_pct: Any = "12",
        cluster_soft_pct: Any = "35",
        cluster_hard_pct: Any = "50", now: Any = None,
        max_snapshot_age_seconds: Any = 300,
    ) -> dict[str, Any]:
        daily_soft = _decimal(daily_drawdown_soft_pct, "daily_soft")
        daily_hard = _decimal(daily_drawdown_hard_pct, "daily_hard", allow_zero=False)
        peak_soft = _decimal(peak_drawdown_soft_pct, "peak_soft")
        peak_hard = _decimal(peak_drawdown_hard_pct, "peak_hard", allow_zero=False)
        cluster_soft = _decimal(cluster_soft_pct, "cluster_soft")
        cluster_hard = _decimal(cluster_hard_pct, "cluster_hard", allow_zero=False)
        if not (daily_soft < daily_hard <= 100 and peak_soft < peak_hard <= 100
                and cluster_soft < cluster_hard <= 100):
            raise SpotRiskStateError("risk_thresholds_out_of_bounds")
        max_age = _decimal(max_snapshot_age_seconds, "max_snapshot_age_seconds", allow_zero=False)
        current_time = _utc(now if now is not None else datetime.now(timezone.utc))
        with closing(self._connect()) as db:
            state = db.execute(
                "SELECT * FROM samer_spot_risk_state WHERE portfolio_id=?",
                (self.portfolio_id,),
            ).fetchone()
            if state is None:
                return {"ready": False, "eligible": False, "reason": "SPOT_RISK_STATE_UNINITIALIZED",
                        "sizing_multiplier": "0", "exchange_order_submitted": False}
            rows = db.execute(
                """SELECT cluster,notional_quote FROM samer_spot_risk_exposure
                WHERE portfolio_id=? AND snapshot_id=?""",
                (self.portfolio_id, state["snapshot_id"]),
            ).fetchall()
        age_seconds = Decimal(str((current_time - _utc(state["snapshot_at"])).total_seconds()))
        if age_seconds < Decimal("-30") or age_seconds > max_age:
            return {"ready": False, "eligible": False, "reason": "SPOT_RISK_SNAPSHOT_STALE",
                    "snapshot_id": state["snapshot_id"], "snapshot_age_seconds": str(age_seconds),
                    "sizing_multiplier": "0", "exchange_order_submitted": False}
        equity = _decimal(state["equity"], "equity", allow_zero=False)
        day_start = _decimal(state["day_start_equity"], "day_start_equity", allow_zero=False)
        high_water = _decimal(state["high_water_equity"], "high_water_equity", allow_zero=False)
        daily_dd = max(Decimal(0), (day_start-equity)/day_start*100)
        peak_dd = max(Decimal(0), (high_water-equity)/high_water*100)
        cluster_totals: dict[str, Decimal] = {}
        for row in rows:
            cluster = str(row["cluster"])
            cluster_totals[cluster] = cluster_totals.get(cluster, Decimal(0)) + _decimal(
                row["notional_quote"], "cluster_exposure"
            )
        cluster_pcts = {k: v / equity * 100 for k, v in cluster_totals.items()}
        max_cluster = max(cluster_pcts.values(), default=Decimal(0))
        hard_reasons = []
        if daily_dd >= daily_hard:
            hard_reasons.append("SPOT_DAILY_DRAWDOWN_HARD_LIMIT")
        if peak_dd >= peak_hard:
            hard_reasons.append("SPOT_PEAK_DRAWDOWN_HARD_LIMIT")
        if max_cluster >= cluster_hard:
            hard_reasons.append("SPOT_CORRELATED_CLUSTER_HARD_LIMIT")
        if hard_reasons:
            multiplier = Decimal(0)
        else:
            multiplier = Decimal(1)
            if daily_dd >= daily_soft:
                multiplier = min(multiplier, Decimal("0.5"))
            if peak_dd >= peak_soft:
                multiplier = min(multiplier, Decimal("0.5"))
            if max_cluster >= cluster_soft:
                multiplier = min(multiplier, Decimal("0.5"))
        return {
            "ready": True, "eligible": multiplier > 0,
            "reason": "|".join(hard_reasons) if hard_reasons else
                      ("SPOT_RISK_REDUCED" if multiplier < 1 else "SPOT_RISK_WITHIN_LIMITS"),
            "portfolio_id": self.portfolio_id,
            "snapshot_id": state["snapshot_id"], "snapshot_at": state["snapshot_at"],
            "snapshot_age_seconds": str(age_seconds),
            "daily_drawdown_pct": str(daily_dd), "peak_drawdown_pct": str(peak_dd),
            "cluster_exposure_pct": {k: str(v) for k, v in cluster_pcts.items()},
            "max_cluster_exposure_pct": str(max_cluster),
            "sizing_multiplier": str(multiplier),
            "exchange_order_submitted": False,
        }
