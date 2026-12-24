"""Adaptive portfolio risk controls with durable equity high-water tracking."""
from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

RISK_POLICY_VERSION = "samer-adaptive-risk-v2"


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
    aggregate_size_multiplier: Decimal
    drawdown_size_multiplier: Decimal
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

        # The 2% portfolio figure is a soft target. Size scales down as
        # aggregate stop-risk rises; only severe drawdown or 5% aggregate risk
        # activates an emergency lock on new SAMER entries.
        daily_emergency = daily_dd >= Decimal("8.0")
        peak_emergency = peak_dd >= Decimal("15.0")
        aggregate_emergency = aggregate_pct >= Decimal("5.0")
        if daily_emergency or peak_emergency or aggregate_emergency:
            allowed = False
            drawdown_multiplier = Decimal("0")
            aggregate_multiplier = Decimal("0")
            multiplier = Decimal("0")
            if aggregate_emergency:
                reason = "AGGREGATE_OPEN_RISK_EMERGENCY_LOCK"
            else:
                reason = "ACCOUNT_DRAWDOWN_EMERGENCY_LOCK"
            budget = Decimal("0")
        else:
            drawdown_multiplier = Decimal("1")
            if daily_dd >= Decimal("4.0") or peak_dd >= Decimal("8.0"):
                drawdown_multiplier = Decimal("0.25")
            elif daily_dd >= Decimal("2.0") or peak_dd >= Decimal("5.0"):
                drawdown_multiplier = Decimal("0.50")
            elif daily_dd >= Decimal("1.0") or peak_dd >= Decimal("3.0"):
                drawdown_multiplier = Decimal("0.75")

            # Scale progressively rather than collapsing to 10% at 4% open
            # risk. The independent 5% emergency headroom remains the hard cap.
            aggregate_multiplier = Decimal("1")
            if aggregate_pct >= Decimal("4.0"):
                aggregate_multiplier = Decimal("0.50")
            elif aggregate_pct >= Decimal("3.0"):
                aggregate_multiplier = Decimal("0.65")
            elif aggregate_pct >= Decimal("2.0"):
                aggregate_multiplier = Decimal("0.80")
            elif aggregate_pct >= Decimal("1.0"):
                aggregate_multiplier = Decimal("0.90")

            multiplier = min(drawdown_multiplier, aggregate_multiplier)
            per_trade_budget = eq * Decimal("0.005") * multiplier * correlation_multiplier
            emergency_headroom = max(Decimal("0"), eq * Decimal("5.0") / 100 - open_risk)
            budget = min(per_trade_budget, emergency_headroom)
            allowed = budget > 0
            if aggregate_multiplier < drawdown_multiplier:
                reason = "AGGREGATE_OPEN_RISK_SIZE_SCALED"
            elif drawdown_multiplier < 1:
                reason = "DRAWDOWN_SIZE_SCALED"
            else:
                reason = "NORMAL_ADAPTIVE_RISK"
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
        aggregate_size_multiplier=aggregate_multiplier,
        drawdown_size_multiplier=drawdown_multiplier,
        correlation_risk_multiplier=correlation_multiplier, reason=reason,
    )
