"""Fail-closed, local-only risk preflight for a future execution release.

This module does not read accounts, control an independent kill switch, persist
risk state, or submit/cancel orders. Callers must supply a verified, fresh
snapshot. A PASS is only a mathematical preflight result, never live readiness.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any


class RiskRejected(ValueError):
    """Raised when an order fails a mandatory risk check."""


@dataclass(frozen=True)
class RiskPolicy:
    # Conservative defaults remain for callers that do not explicitly opt out.
    # The live bridge opts out only in its owner-approved dynamic sizing policy.
    per_trade_risk_pct: Decimal | None = Decimal("0.005")
    daily_loss_limit_pct: Decimal | None = Decimal("0.02")
    portfolio_open_risk_pct: Decimal | None = Decimal("0.015")
    max_leverage: Decimal | None = Decimal("3")
    max_single_position_notional_pct: Decimal | None = Decimal("0.10")
    max_snapshot_age_seconds: Decimal = Decimal("5")


@dataclass(frozen=True)
class RiskSnapshot:
    equity: Any
    available_margin: Any
    daily_realized_pnl: Any
    portfolio_open_risk: Any
    snapshot_age_seconds: Any
    kill_switch_state_verified: bool
    kill_switch_active: bool


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    reasons: tuple[str, ...]
    risk_amount: str
    notional: str
    required_margin: str


def _d(value: Any, field: str, *, allow_negative: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise RiskRejected(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise RiskRejected(f"invalid_{field}") from None
    if not result.is_finite() or (not allow_negative and result < 0):
        raise RiskRejected(f"invalid_{field}")
    return result


def evaluate_order_risk(
    *,
    side: str,
    quantity: Any,
    entry_price: Any,
    stop_price: Any,
    leverage: Any,
    snapshot: RiskSnapshot,
    contract_multiplier: Any = "1",
    policy: RiskPolicy = RiskPolicy(),
) -> RiskDecision:
    """Evaluate an order using caller-supplied values; no I/O or exchange mutation."""
    side_value = str(side or "").strip().upper()
    if side_value not in {"BUY", "SELL"}:
        raise RiskRejected("invalid_side")

    qty = _d(quantity, "quantity")
    entry = _d(entry_price, "entry_price")
    stop = _d(stop_price, "stop_price")
    lev = _d(leverage, "leverage")
    multiplier = _d(contract_multiplier, "contract_multiplier")
    equity = _d(snapshot.equity, "equity")
    margin = _d(snapshot.available_margin, "available_margin")
    daily_pnl = _d(snapshot.daily_realized_pnl, "daily_realized_pnl", allow_negative=True)
    open_risk = _d(snapshot.portfolio_open_risk, "portfolio_open_risk")
    age = _d(snapshot.snapshot_age_seconds, "snapshot_age_seconds")

    if qty <= 0 or entry <= 0 or stop <= 0 or lev <= 0 or multiplier <= 0 or equity <= 0:
        raise RiskRejected("non_positive_order_or_account_value")
    if side_value == "BUY" and stop >= entry:
        raise RiskRejected("long_stop_must_be_below_entry")
    if side_value == "SELL" and stop <= entry:
        raise RiskRejected("short_stop_must_be_above_entry")

    reasons: list[str] = []
    if not snapshot.kill_switch_state_verified:
        reasons.append("independent_kill_switch_state_unverified")
    if snapshot.kill_switch_active:
        reasons.append("kill_switch_active")
    if age > policy.max_snapshot_age_seconds:
        reasons.append("account_snapshot_stale")
    if policy.max_leverage is not None and lev > policy.max_leverage:
        reasons.append("leverage_limit_exceeded")

    # Toobit order quantity and position snapshots are contracts. Convert to
    # underlying asset units before computing USDT notional, loss and margin.
    underlying_qty = qty * multiplier
    notional = underlying_qty * entry
    risk_amount = underlying_qty * abs(entry - stop)
    required_margin = notional / lev
    if policy.max_single_position_notional_pct is not None and notional > equity * policy.max_single_position_notional_pct:
        reasons.append("single_position_notional_limit_exceeded")
    if policy.per_trade_risk_pct is not None and risk_amount > equity * policy.per_trade_risk_pct:
        reasons.append("per_trade_risk_limit_exceeded")
    if policy.portfolio_open_risk_pct is not None and open_risk + risk_amount > equity * policy.portfolio_open_risk_pct:
        reasons.append("portfolio_open_risk_limit_exceeded")
    if policy.daily_loss_limit_pct is not None and daily_pnl <= -(equity * policy.daily_loss_limit_pct):
        reasons.append("daily_loss_lock_active")
    if required_margin > margin:
        reasons.append("insufficient_available_margin")

    return RiskDecision(
        approved=not reasons,
        reasons=tuple(reasons),
        risk_amount=format(risk_amount, "f"),
        notional=format(notional, "f"),
        required_margin=format(required_margin, "f"),
    )


def require_risk_approval(**kwargs: Any) -> RiskDecision:
    decision = evaluate_order_risk(**kwargs)
    if not decision.approved:
        raise RiskRejected(",".join(decision.reasons))
    return decision
