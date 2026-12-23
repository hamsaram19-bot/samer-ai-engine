"""Adaptive portfolio risk controls with durable equity high-water tracking."""
from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

RISK_POLICY_VERSION = "samer-adaptive-risk-v1"


class AdaptiveRiskError(RuntimeError):
    pass


def _d(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise AdaptiveRiskError(f"invalid_{field}") from None
    if not result.is_finite() or result <= 0:
        raise AdaptiveRiskError(f"invalid_{field}")
    return result


@dataclass(frozen=True)
class AdaptiveRiskDecision:
    allowed: bool
    quantity_risk_budget_usdt: Decimal
    size_multiplier: Decimal
    daily_drawdown_pct: Decimal
    peak_drawdown_pct: Decimal
    aggregate_risk_pct: Decimal
    correlation_risk_multiplier: Decimal
    reason: str
    policy_version: str = RISK_POLICY_VERSION


def _state_path() -> str:
    path = os.getenv("SAMER_SQLITE_PATH", "/data/samer.db")
    if path == ":memory:":
        raise AdaptiveRiskError("durable_risk_storage_required")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return path


def evaluate_and_record_adaptive_risk(
    *, equity: Any, existing_open_risk: Any, candidate_risk_per_unit: Any,
    correlation_risk_multiplier: Any = "1",
    now: datetime | None = None, db_path: str | None = None,
) -> AdaptiveRiskDecision:
    """Apply soft scaling and rare account-wide emergency lock; no exchange I/O."""
    eq = _d(equity, "equity")
    open_risk = Decimal(str(existing_open_risk))
    unit_risk = _d(candidate_risk_per_unit, "candidate_risk_per_unit")
    correlation_multiplier = _d(correlation_risk_multiplier, "correlation_risk_multiplier")
    if correlation_multiplier > 1:
        raise AdaptiveRiskError("invalid_correlation_risk_multiplier")
    if not open_risk.is_finite() or open_risk < 0:
        raise AdaptiveRiskError("invalid_existing_open_risk")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise AdaptiveRiskError("timezone_aware_time_required")
    now = now.astimezone(timezone.utc)
    day = now.date().isoformat()
    path = db_path or _state_path()
    with sqlite3.connect(path, timeout=10) as db:
        db.execute("PRAGMA busy_timeout=10000")
        db.execute("""CREATE TABLE IF NOT EXISTS samer_adaptive_risk_state (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            utc_day TEXT NOT NULL, day_start_equity TEXT NOT NULL,
            peak_equity TEXT NOT NULL, last_equity TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        row = db.execute(
            "SELECT utc_day,day_start_equity,peak_equity,last_equity FROM samer_adaptive_risk_state WHERE singleton=1"
        ).fetchone()
        if row is None:
            day_start = peak = eq
        else:
            stored_day_start, stored_peak = _d(row[1], "stored_day_start"), _d(row[2], "stored_peak")
            day_start = eq if row[0] != day else stored_day_start
            peak = max(stored_peak, eq)
        daily_dd = max(Decimal("0"), (day_start - eq) / day_start * 100)
        peak_dd = max(Decimal("0"), (peak - eq) / peak * 100)
        aggregate_pct = open_risk / eq * 100

        # Hard emergency lock is intentionally reserved for severe account-level
        # drawdown; lesser stress scales risk rather than disabling the scanner.
        if daily_dd >= Decimal("4.0") or peak_dd >= Decimal("10.0"):
            allowed, multiplier, reason = False, Decimal("0"), "ACCOUNT_DRAWDOWN_EMERGENCY_LOCK"
        else:
            multiplier = Decimal("1")
            if daily_dd >= Decimal("2.0") or peak_dd >= Decimal("5.0"):
                multiplier = Decimal("0.50")
                reason = "DRAWDOWN_SIZE_REDUCED_50_PERCENT"
            elif daily_dd >= Decimal("1.0") or peak_dd >= Decimal("3.0"):
                multiplier = Decimal("0.75")
                reason = "DRAWDOWN_SIZE_REDUCED_25_PERCENT"
            else:
                reason = "NORMAL_ADAPTIVE_RISK"
            aggregate_limit = Decimal("2.0")
            remaining = max(Decimal("0"), eq * aggregate_limit / 100 - open_risk)
            per_trade_budget = min(eq * Decimal("0.005") * multiplier * correlation_multiplier, remaining)
            allowed = per_trade_budget > 0
            if not allowed:
                reason = "AGGREGATE_OPEN_RISK_BUDGET_EXHAUSTED"
        budget = min(eq * Decimal("0.005") * multiplier * correlation_multiplier, max(Decimal("0"), eq * Decimal("2.0") / 100 - open_risk)) if allowed else Decimal("0")
        db.execute(
            """INSERT INTO samer_adaptive_risk_state(singleton,utc_day,day_start_equity,peak_equity,last_equity,updated_at)
               VALUES(1,?,?,?,?,?) ON CONFLICT(singleton) DO UPDATE SET
               utc_day=excluded.utc_day,day_start_equity=excluded.day_start_equity,
               peak_equity=excluded.peak_equity,last_equity=excluded.last_equity,updated_at=excluded.updated_at""",
            (day, str(day_start), str(peak), str(eq), now.isoformat()),
        )
        db.commit()
    return AdaptiveRiskDecision(
        allowed=allowed, quantity_risk_budget_usdt=budget,
        size_multiplier=multiplier, daily_drawdown_pct=daily_dd,
        peak_drawdown_pct=peak_dd, aggregate_risk_pct=aggregate_pct,
        correlation_risk_multiplier=correlation_multiplier, reason=reason,
    )
